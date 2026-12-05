"""Differentiable P/S first arrivals in a regional 1-D layered half-space."""

import torch
from torch import nn

MAX_DISTANCE_KM = 600.0


class LayeredTravelTime(nn.Module):
    """Direct, transmitted and critically refracted rays through IASP91 layers."""

    def __init__(self, coordinate_mode):
        super().__init__()
        self.geographic = coordinate_mode == "geographic"
        # The pinned locator uses parameters() to find the device. Physical
        # constants are fixed by the profile identifier, never loaded as weights.
        self._device_marker = nn.Parameter(torch.empty(0), requires_grad=False)
        self.register_buffer(
            "tops", torch.tensor([-20.0, 20.0, 35.0]), persistent=False
        )
        self.register_buffer(
            "bottoms", torch.tensor([20.0, 35.0, 70.0]), persistent=False
        )
        self.register_buffer(
            "velocities",
            torch.tensor([[5.80, 6.50, 8.04], [3.36, 3.75, 4.47]]),
            persistent=False,
        )

    def horizontal_distance(self, receiver, source):
        if not self.geographic:
            return torch.linalg.vector_norm(receiver[:, :2] - source[:, :2], dim=-1)
        lon, lat = receiver[:, 0].deg2rad(), receiver[:, 1].deg2rad()
        lon_src, lat_src = source[:, 0].deg2rad(), source[:, 1].deg2rad()
        # atan2 of the chord components is well-conditioned at small distances.
        chord = torch.stack(
            (
                ((lat - lat_src) / 2).sin(),
                ((lon - lon_src) / 2).sin()
                * (lat.cos() * lat_src.cos()).clamp_min(0).sqrt(),
            ),
            dim=-1,
        )
        half = torch.linalg.vector_norm(chord, dim=-1)
        return 12742.0 * torch.asin(half.clamp_max(1 - 1e-7))

    def thickness(self, lo, hi):
        return (
            torch.minimum(hi[:, None], self.bottoms)
            - torch.maximum(lo[:, None], self.tops)
        ).clamp_min(0)

    def forward(self, receiver, source):
        distance = self.horizontal_distance(receiver, source)[:, None]
        lo = torch.minimum(receiver[:, 2], source[:, 2])
        hi = torch.maximum(receiver[:, 2], source[:, 2])
        thickness = self.thickness(lo, hi)[:, None, :]
        speeds = self.velocities
        crosses_layers = (thickness > 0).sum(dim=-1) > 1
        vmax = torch.where(thickness > 0, speeds, 0).amax(dim=-1).clamp_min(1)
        # Snell's law fixes horizontal slowness along every leg. Solve for the
        # ray parameter, then differentiate the stationary travel-time expression.
        with torch.no_grad():
            lower = torch.zeros_like(vmax)
            upper = (1 - 1e-7) / vmax
            for _ in range(19):
                p = (lower + upper) / 2
                u = p[..., None] * speeds
                offset = (thickness * u * (1 - u.square()).clamp_min(1e-7).rsqrt()).sum(
                    dim=-1
                )
                lower = torch.where(offset < distance, p, lower)
                upper = torch.where(offset < distance, upper, p)
            p = (lower + upper) / 2
        incidence = p[..., None] * speeds
        direct = p * distance + (
            thickness / speeds * (1 - incidence.square()).clamp_min(1e-7).sqrt()
        ).sum(dim=-1)
        layer = (((lo + hi) / 2)[:, None] >= self.tops[1:]).sum(dim=-1)
        straight = (
            torch.linalg.vector_norm(
                torch.cat((distance, (hi - lo)[:, None]), dim=-1), dim=-1
            )[:, None]
            / speeds.T[layer]
        )
        earliest = torch.where(crosses_layers, direct, straight)

        for index in (1, 2):
            interface = self.tops[index].expand_as(lo)
            legs = (
                self.thickness(receiver[:, 2], interface)
                + self.thickness(source[:, 2], interface)
            )[:, None, :index]
            upper_speeds = speeds[:, :index]
            interface_speed = speeds[:, index]
            critical_sine = upper_speeds / interface_speed[:, None]
            critical_cosine = (1 - critical_sine.square()).sqrt()
            min_offset = (legs * critical_sine / critical_cosine).sum(dim=-1)
            refracted = distance / interface_speed + (
                legs * critical_cosine / upper_speeds
            ).sum(dim=-1)
            reaches_interface = (hi <= interface)[:, None] & (distance >= min_offset)
            earliest = torch.where(
                reaches_interface, torch.minimum(earliest, refracted), earliest
            )
        return earliest
