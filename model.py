import math
import torch
from torch import nn
import torch.nn.functional as F
from torchvision import models, ops


class DETR(nn.Module):
    """
    DEFR model class witch instanciates all layers of DETR.
    A forward pass goes through the following layers:
      1. Backbone Call(currently frozen resnet 34);
      2. Backbone Featuremap Projection to d_model of transformer;
      3. Encoder of Transformer;
      4. Decoder of Transformer;
      5. Class and BBox MLP.
    """

    def __init__(
        self,
        backbone_channels: int,
        d_model: int,
        num_queries: int,
        num_classes: int,
        num_encoder_layers: int,
        num_decoder_layers: int,
        encoder_attn_heads: int,
        decoder_attn_heads: int,
        ff_inner_dim: int,
        cls_cost_weight: float,
        l1_cost_weight: float,
        giou_cost_weight: float,
        bg_cls_weight: float,
        nms_threshold: float,
        bg_class_idx: int,
        frozen_backbone: bool=False,
        dropout_prob: float=0.1,
    ) -> None:
        super().__init__()
        self._backbone_channels = backbone_channels
        self._d_model = d_model
        self._num_queries = num_queries
        self._num_classes = num_classes
        self._num_decoder_layers = num_decoder_layers
        self._cls_cost_weight = cls_cost_weight
        self._l1_cost_weight = l1_cost_weight
        self._giou_cost_weight = giou_cost_weight
        self._bg_cls_weight = bg_cls_weight
        self._nms_threshold = nms_threshold
        self._bg_class_idx = bg_class_idx
        valid_bg_idx = self._bg_class_idx == 0 or self._bg_class_idx == (self._num_classes - 1)
        assert valid_bg_idx, "Background can only be 0 or num_classes - 1."

        self.backbone = nn.Sequential(
            *list(
                models.resnet34(
                    weights=models.ResNet34_Weights.IMAGENET1K_V1, norm_layer=ops.FrozenBatchNorm2d).children()
            )[:-2]
        )
        if frozen_backbone:
            for param in self.backbone.parameters():
                param.requires_grad = False

        self.backbone_proj = nn.Conv2d(self._backbone_channels, self._d_model, kernel_size=1)
        self.encoder = TransformerEncoder(
            num_layers=num_encoder_layers, num_heads=encoder_attn_heads, d_model=d_model, ff_inner_dim=ff_inner_dim,
            dropout_prob=dropout_prob)
        self.query_embed = nn.Parameter(torch.randn(self._num_queries, self._d_model))
        self.decoder = TransformerDecoder(
            num_layers=num_decoder_layers, num_heads=decoder_attn_heads, d_model=d_model, ff_inner_dim=ff_inner_dim,
            dropout_prob=dropout_prob)
        self.class_mlp = nn.Linear(self._d_model, self._num_classes)
        self.bbox_mlp = nn.Sequential(
            nn.Linear(self._d_model, self._d_model),
            nn.ReLU(),
            nn.Linear(self._d_model, self._d_model),
            nn.ReLU(),
            nn.Linear(self._d_model, 4),
        )
