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
    else:
        logger.warning("The action named {action} is not implemented.", action=action)
    sys.exit(0)


if __name__ == '__main__':
    main()
