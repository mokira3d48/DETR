import sys
import os
import random
from typing import Dict, Any

import numpy as np
import yaml
from tqdm import tqdm
from loguru import logger

import torch
from torch.utils.data.dataloader import DataLoader
from torch.optim.lr_scheduler import MultiStepLR

from detr.model import DETR
from detr.datasets.voc import VOCDataset

_device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
if torch.backends.mps.is_available():
    _device = torch.device('mps')
    logger.info('Using mps')


def collate_function(data):
    return tuple(zip(*data))


def get_iou(det, gt):
    det_x1, det_y1, det_x2, det_y2 = det
    gt_x1, gt_y1, gt_x2, gt_y2 = gt

    x_left = max(det_x1, gt_x1)
    y_top = max(det_y1, gt_y1)
    x_right = min(det_x2, gt_x2)
    y_bottom = min(det_y2, gt_y2)

    if x_right < x_left or y_bottom < y_top:
        return 0.0

    area_intersection = (x_right - x_left) * (y_bottom - y_top)
    det_area = (det_x2 - det_x1) * (det_y2 - det_y1)
    gt_area = (gt_x2 - gt_x1) * (gt_y2 - gt_y1)
    area_union = float(det_area + gt_area - area_intersection + 1E-6)
    iou = area_intersection / area_union
    return iou


def compute_map(det_boxes, gt_boxes, iou_threshold=0.5, method='area', difficult=None):
    # det_boxes = [
    #   {
    #       'person' : [[x1, y1, x2, y2, score], ...],
    #       'car' : [[x1, y1, x2, y2, score], ...]
    #   }
    #   {det_boxes_img_2},
    #   ...
    #   {det_boxes_img_N},
    # ]
    #
    # gt_boxes = [
    #   {
    #       'person' : [[x1, y1, x2, y2], ...],
    #       'car' : [[x1, y1, x2, y2], ...]
    #   },
    #   {gt_boxes_img_2},
    #   ...
    #   {gt_boxes_img_N},
    # ]

    gt_labels = {cls_key for im_gt in gt_boxes for cls_key in im_gt.keys()}
    gt_labels = sorted(gt_labels)

    all_aps = {}
    # average precisions for ALL classes
    aps = []
    for idx, label in enumerate(gt_labels):
        # Get detection predictions of this class
        cls_dets = [
            [im_idx, im_dets_label] for im_idx, im_dets in enumerate(det_boxes)
            if label in im_dets for im_dets_label in im_dets[label]
        ]

        # cls_dets = [
        #   (0, [x1_0, y1_0, x2_0, y2_0, score_0]),
        #   ...
        #   (0, [x1_M, y1_M, x2_M, y2_M, score_M]),
        #   (1, [x1_0, y1_0, x2_0, y2_0, score_0]),
        #   ...
        #   (1, [x1_N, y1_N, x2_N, y2_N, score_N]),
        #   ...
        # ]

        # Sort them by confidence score
        cls_dets = sorted(cls_dets, key=lambda k: -k[1][-1])

        # For tracking which gt boxes of this class have already been matched
        gt_matched = [[False for _ in im_gts[label]] for im_gts in gt_boxes]
        # Number of gt boxes for this class for recall calculation
        num_gts = sum([len(im_gts[label]) for im_gts in gt_boxes])
        num_difficults = sum([sum(difficults_label[label])
                              for difficults_label in difficult])

        tp = [0] * len(cls_dets)
        fp = [0] * len(cls_dets)

        # For each prediction
        for det_idx, (im_idx, det_pred) in enumerate(cls_dets):
            # Get gt boxes for this image and this label
            im_gts = gt_boxes[im_idx][label]
            im_gt_difficults = difficult[im_idx][label]

            max_iou_found = -1
            max_iou_gt_idx = -1

            # Get best matching gt box
            for gt_box_idx, gt_box in enumerate(im_gts):
                gt_box_iou = get_iou(det_pred[:-1], gt_box)
                if gt_box_iou > max_iou_found:
                    max_iou_found = gt_box_iou
                    max_iou_gt_idx = gt_box_idx
            # TP only if iou >= threshold and this gt has not yet been matched
            if max_iou_found >= iou_threshold:
                if not gt_matched[im_idx][max_iou_gt_idx]:
                    # If tp then we set this gt box as matched
                    gt_matched[im_idx][max_iou_gt_idx] = True
                    tp[det_idx] = 1
                else:
                    fp[det_idx] = 1
            else:
                fp[det_idx] = 1

        # Cumulative tp and fp
        tp = np.cumsum(tp)
        fp = np.cumsum(fp)

        eps = np.finfo(np.float32).eps
        # recalls = tp / np.maximum(num_gts, eps)
        recalls = tp / np.maximum(num_gts - num_difficults, eps)
        precisions = tp / np.maximum((tp + fp), eps)

        if method == 'area':
            recalls = np.concatenate(([0.0], recalls, [1.0]))
            precisions = np.concatenate(([0.0], precisions, [0.0]))

            # Replace precision values with recall r with maximum precision value
            # of any recall value >= r
            # This computes the precision envelope
            for i in range(precisions.size - 1, 0, -1):
                precisions[i - 1] = np.maximum(precisions[i - 1], precisions[i])
            # For computing area, get points where recall changes value
            i = np.where(recalls[1:] != recalls[:-1])[0]
            # Add the rectangular areas to get ap
            ap = np.sum((recalls[i + 1] - recalls[i]) * precisions[i + 1])
        elif method == 'interp':
            ap = 0.0
            for interp_pt in np.arange(0, 1 + 1E-3, 0.1):
                # Get precision values for recall values >= interp_pt
                prec_interp_pt = precisions[recalls >= interp_pt]

                # Get max of those precision values
                prec_interp_pt= prec_interp_pt.max() if prec_interp_pt.size>0.0 else 0.0
                ap += prec_interp_pt
            ap = ap / 11.0
        else:
            raise ValueError('Method can only be area or interp')
        if num_gts > 0:
            aps.append(ap)
            all_aps[label] = ap
        else:
            all_aps[label] = np.nan
    # compute mAP at provided iou threshold
    mean_ap = sum(aps) / len(aps)
    return mean_ap, all_aps


def load_model_and_dataset(config: Dict[str, Any]) -> None:
    dataset_config = config['dataset_params']
    model_config = config['model_params']
    train_config = config['train_params']

    voc = VOCDataset('test',
                     im_sets=dataset_config['test_im_sets'],
                     im_size=dataset_config['im_size'])
    test_dataset = DataLoader(voc, batch_size=1, shuffle=False)

    model = DETR(
        config=model_config,
        num_classes=dataset_config['num_classes'],
        bg_class_idx=dataset_config['bg_class_idx'],
    )
    model.to(device=torch.device(_device))
    model.eval()

    assert os.path.exists(os.path.join(train_config['task_name'],
                                       train_config['ckpt_name'])), \
        "No checkpoint exists at {}".format(os.path.join(train_config['task_name'],
                                                         train_config['ckpt_name']))
    model.load_state_dict(torch.load(os.path.join(train_config['task_name'],
                                                       train_config['ckpt_name']),
                                     map_location=_device))
    return model, voc, test_dataset, config


def evaluate_map(config: Dict[str, Any]) -> None:
    model, voc, test_dataset, config = load_model_and_dataset(config)

    gts = []
    preds = []
    difficults = []
    for im_tensor, target, _ in tqdm(test_dataset):
        im_tensor = im_tensor.float().to(_device)
        target_bboxes = target['boxes'].float()[0].to(_device)
        target_labels = target['labels'].long()[0].to(_device)
        difficult = target['difficult'].long()[0].to(_device)
        detr_output = model(
            im_tensor,
            score_thresh=config['train_params']['eval_score_threshold'],
            use_nms=config['train_params']['use_nms_eval']
        )
        detr_detections = detr_output['detections']

        boxes = detr_detections[0]['boxes']
        labels = detr_detections[0]['labels']
        scores = detr_detections[0]['scores']

        pred_boxes = {}
        gt_boxes = {}
        difficult_boxes = {}

        for label_name in voc.label2idx:
            pred_boxes[label_name] = []
            gt_boxes[label_name] = []
            difficult_boxes[label_name] = []

        for idx, box in enumerate(boxes):
            x1, y1, x2, y2 = box.detach().cpu().numpy()
            label = labels[idx].detach().cpu().item()
            score = scores[idx].detach().cpu().item()
            label_name = voc.idx2label[label]
            pred_boxes[label_name].append([x1, y1, x2, y2, score])
        for idx, box in enumerate(target_bboxes):
            x1, y1, x2, y2 = box.detach().cpu().numpy()
            label = target_labels[idx].detach().cpu().item()
            label_name = voc.idx2label[label]
            gt_boxes[label_name].append([x1, y1, x2, y2])
            difficult_boxes[label_name].append(difficult[idx].detach().cpu().item())

        gts.append(gt_boxes)
        preds.append(pred_boxes)
        difficults.append(difficult_boxes)

    mean_ap, all_aps = compute_map(preds, gts, method='area', difficult=difficults)
    print('Class Wise Average Precisions')
    for idx in range(len(voc.idx2label)):
        print('AP for class {} = {:.4f}'.format(voc.idx2label[idx],
                                                all_aps[voc.idx2label[idx]]))
    print('Mean Average Precision : {:.4f}'.format(mean_ap))


def train(config: Dict[str, any]) -> None:
    dataset_config = config['dataset_params']
    train_config = config['train_params']
    model_config = config['model_params']

    seed = train_config['seed']
    torch.manual_seed(seed)
    np.random.seed(seed)
    random.seed(seed)

    voc = VOCDataset('train',
                     im_sets=dataset_config['train_im_sets'],
                     im_size=dataset_config['im_size'])
    train_dataset = DataLoader(voc,
                               batch_size=train_config['batch_size'],
                               shuffle=True,
                               num_workers=4,
                               collate_fn=collate_function)

    ## Instantiate model and load checkpoint if present;
    # model, config = detr(um_classes=dataset_config['num_classes'],
    #                      bg_class_idx=dataset_config['bg_class_idx'],
    #                      **model_config)
    model = DETR(config=model_config,
                 num_classes=dataset_config['num_classes'],
                 bg_class_idx=dataset_config['bg_class_idx'])
    model.to(_device)
    model.train()

    if os.path.exists(os.path.join(train_config['task_name'], train_config['ckpt_name'])):
        state_dict = torch.load(
            f=os.path.join(train_config['task_name'], train_config['ckpt_name']),
            map_location=_device
        )
        model.load_state_dict(state_dict)
        logger.info('Loading checkpoint as one exists')

    if not os.path.exists(train_config['task_name']):
        os.mkdir(train_config['task_name'])

    optimizer = torch.optim.AdamW(
        params=filter(lambda p: p.requires_grad, model.parameters()),
        lr=train_config['lr'],
        weight_decay=1E-4
    )

    # backbone_params = [
    #     p for n, p in model.named_parameters() if 'backbone.' in n]
    # transformer_params = [
    #     p for n, p in model.named_parameters() if 'backbone.' not in n]
    # optimizer = torch.optim.AdamW([
    #     {'params': backbone_params, 'lr': train_config['lr']*0.1},
    #     {'params': transformer_params, 'lr': train_config['lr']},
    # ], weight_decay=1e-4)

    lr_scheduler = MultiStepLR(optimizer, milestones=train_config['lr_steps'], gamma=0.1)

    acc_steps = train_config['acc_steps']
    num_epochs = train_config['num_epochs']
    steps = 0
    for i in range(num_epochs):
        logger.info(("-" * 120))
        logger.info("Epoch: {epoch}/{num_epochs}", epoch=i, num_epochs=num_epochs)
    
        detr_classification_losses = []
        detr_localization_losses = []
        
        pbar_desc = "Box_loss: {0} - Cls_loss {1} | training"
        pbar = tqdm(total=len(train_dataset), leave=False, desc=pbar_desc.format('--', '--'))

        for _, (ims, targets, _) in enumerate(train_dataset, 1):
            for target in targets:
                target['boxes'] = target['boxes'].float().to(_device)
                target['labels'] = target['labels'].long().to(_device)
            images = torch.stack([im.float().to(_device) for im in ims], dim=0)
            batch_losses = model(images, targets)['loss']

            loss = (sum(batch_losses['classification']) + sum(batch_losses['bbox_regression']))

            detr_classification_losses.append(sum(batch_losses['classification']).item())
            detr_localization_losses.append(sum(batch_losses['bbox_regression']).item())
            loss = loss / acc_steps
            if torch.isnan(loss):
                logger.warning('Loss is becoming nan. Jumping to next.')
                continue
            loss.backward()

            msg = pbar_desc.format(
                f'{np.mean(detr_classification_losses):7.4f}',
                f'{np.mean(detr_localization_losses):7.4f}'
            )

            steps += images.shape[0]
            if steps >= acc_steps:
                optimizer.step()
                optimizer.zero_grad()
                lr_scheduler.step()

                pbar.write(msg)
                steps = 0
            # if steps % train_config['log_steps'] == 0:
            #     loss_output = ''
            #     loss_output += 'DETR Classification Loss : {:.4f}'.format(
            #         np.mean(detr_classification_losses))
            #     loss_output += ' | DETR Localization Loss : {:.4f}'.format(
            #         np.mean(detr_localization_losses))

            pbar.set_description(msg)
            pbar.set_postfix({'LR': optimizer.param_groups[0]['lr']})
            pbar.update(1)

        optimizer.step()
        optimizer.zero_grad()

        logger.info('Finished epoch {}'.format(i+1))
        loss_output = ''
        loss_output += 'DETR Classification Loss : {:.4f}'.format(np.mean(detr_classification_losses))
        loss_output += ' | DETR Localization Loss : {:.4f}'.format(np.mean(detr_localization_losses))
        logger.info(loss_output)

        torch.save(model.state_dict(), os.path.join(train_config['task_name'], train_config['ckpt_name']))

    logger.info('Done Training...')


def main() -> None:
    """Main function"""
    action = 'train'
    config_path = 'configs/voc.yaml'
    if len(sys.argv) > 1:
        action = sys.argv[1]
    if len(sys.argv) > 2:
        config_path = sys.argv[2]

    import json

    if action == 'train':
        # Read the config file #
        with open(config_path, 'r') as file:
            try:
                config = yaml.safe_load(file)
            except yaml.YAMLError as exc:
                logger.exception(exc)
                sys.exit(1)
            logger.info(json.dumps(config, indent=2))
        train(config)
    elif action == 'eval':
        # Read the config file #
        with open(config_path, 'r') as file:
            try:
                config = yaml.safe_load(file)
            except yaml.YAMLError as exc:
                logger.exception(exc)
                sys.exit(1)
            logger.info(json.dumps(config, indent=2))
        evaluate_map(config)
    else:
        logger.warning("The action named {action} is not implemented.", action=action)
    sys.exit(0)


if __name__ == '__main__':
    main()
