import math
import torch
from torch import nn
import torch.nn.functional as F
from torchvision import models, ops


class TransformerEncoder(nn.Module):

    def __init__(
        self,
        num_layers: int,
        num_heads: int,
        d_model: int,
        ff_inner_dim: int,
        dropout_prob: float=0.2
    ) -> None:
        super().__init__()
        self._num_layers = num_layers
        self._dropout_prob = dropout_prob

        ## Self Attention Module for all encoder layers;
        self.attns = nn.ModuleList([nn.MultiheadAttention(d_model, num_heads, dropout_prob) for _ in range(num_layers)])
        
        ## MLP Module for all encoder layers;
        self.ffs = nn.ModuleList([
            nn.Sequential(
                nn.Linear(d_model, ff_inner_dim),
                nn.ReLU(),
                nn.Dropout(self._dropout_prob),
                nn.Linear(ff_inner_dim, d_model),)
            for _ in range(num_layers)
        ])

        ## Norm for Self Attention for all encoder layers;
        self.attn_norms = nn.ModuleList([nn.LayerNorm(d_model) for _ in range(num_layers)])

        ## Norm for MLP for all encoder layers;
        self.ff_norms = nn.ModuleList([nn.LayerNorm(d_model) for _ in range(num_layers)])

        ## Dropout for Self Attention for all encoder layers;
        self.attn_dropouts = nn.ModuleList([nn.Dropout(self._dropout_prob) for _ in range(num_layers)])

        ## Norm for encoder output;
        self.output_norm = nn.LayerNorm(d_model)
    
    def forward(self, x: torch.Tensor, spatial_position_embedding: torch.Tensor) -> torch.Tensor:
        out = x
        attn_weights = []
        for i in range(self._num_layers):
            ## Norm, Self Attention, Dropout and Residual;
            in_attn = self.attn_norms[i](out)
            ## Add spatial position embedding to q, k for self attention;
            q = in_attn + spatial_position_embedding
            k = in_attn + spatial_position_embedding
            out_attn, attn_weight = self.attns[i](query=q, key=k, value=in_attn)
            attn_weights.append(attn_weight)
            out_attn = self.attn_dropouts[i](out_attn)
            out = out + out_attn

            ## Norm, MLP, Dropout and Residual;
            in_ff = self.ff_norms[i](out)
            out_ff = self.ffs[i](in_ff)
            out_ff = self.ff_dropouts[i](out_ff)
            out = out + out_ff

        ## Output Normalization;
        out = self.output_norm(out)
        return out, torch.stack(attn_weights)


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
            nn.Linear(self._d_model, 4),)
        
