"""The pose-type classifier network."""

from torch import nn


class PoseClassifier(nn.Module):
    """Small MLP: flattened landmarks in, one logit per pose type out."""

    def __init__(self, in_features: int, num_classes: int, hidden: list[int], dropout: float):
        super().__init__()
        layers, width = [], in_features
        for size in hidden:
            layers += [nn.Linear(width, size), nn.LayerNorm(size), nn.ReLU(), nn.Dropout(dropout)]
            width = size
        layers.append(nn.Linear(width, num_classes))
        self.net = nn.Sequential(*layers)

    def forward(self, x):
        return self.net(x)
