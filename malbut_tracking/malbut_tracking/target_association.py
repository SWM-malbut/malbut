"""Associate camera identities and fuse compatible sensor observations."""

from dataclasses import dataclass
import math

from .geometry import Point2D, distance


@dataclass(frozen=True)
class TargetCandidate:
    """One confidence-filtered person observation in the global frame."""

    source_index: int
    position: Point2D
    confidence: float
    observed_track_id: str
    ray_origin: Point2D | None = None

    def residual(self, reference: Point2D) -> float:
        """Use only lateral error when the observation has no reliable range."""
        if self.ray_origin is None:
            return distance(self.position, reference)
        dx = self.position.x - self.ray_origin.x
        dy = self.position.y - self.ray_origin.y
        px = reference.x - self.ray_origin.x
        py = reference.y - self.ray_origin.y
        length = math.hypot(dx, dy)
        if length <= 1e-6 or px * dx + py * dy <= 0.0:
            return math.inf
        return abs(px * dy - py * dx) / length


def fuse_camera_bearing_with_lidar_range(
    robot_position: Point2D,
    camera_position: Point2D,
    lidar_position: Point2D,
    maximum_lateral_error_m: float,
    maximum_range_error_m: float | None,
) -> Point2D | None:
    """Fuse camera bearing with one geometrically consistent LiDAR range."""
    if maximum_lateral_error_m <= 0.0 or (
        maximum_range_error_m is not None and maximum_range_error_m <= 0.0
    ):
        raise ValueError('camera-LiDAR fusion gates must be positive')
    camera_dx = camera_position.x - robot_position.x
    camera_dy = camera_position.y - robot_position.y
    lidar_dx = lidar_position.x - robot_position.x
    lidar_dy = lidar_position.y - robot_position.y
    camera_range = (camera_dx * camera_dx + camera_dy * camera_dy) ** 0.5
    lidar_range = (lidar_dx * lidar_dx + lidar_dy * lidar_dy) ** 0.5
    if camera_range <= 1e-6 or lidar_range <= 1e-6:
        return None
    direction_x = camera_dx / camera_range
    direction_y = camera_dy / camera_range
    forward_projection = lidar_dx * direction_x + lidar_dy * direction_y
    lateral_error = abs(lidar_dx * direction_y - lidar_dy * direction_x)
    if (
        forward_projection <= 0.0
        or lateral_error > maximum_lateral_error_m
        or (
            maximum_range_error_m is not None
            and abs(lidar_range - camera_range) > maximum_range_error_m
        )
    ):
        return None
    return Point2D(
        robot_position.x + direction_x * lidar_range,
        robot_position.y + direction_y * lidar_range,
    )


def select_target_candidate(
    candidates: list[TargetCandidate],
    predicted_position: Point2D | None,
    *,
    preferred_track_id: str = '',
    maximum_residual_m: float = math.inf,
    fallback_reference: Point2D | None = None,
    fallback_maximum_residual_m: float = math.inf,
) -> TargetCandidate | None:
    """Prefer a consistent existing ID; allow safe reacquisition near last pose."""
    if not candidates:
        return None
    if predicted_position is None:
        if preferred_track_id:
            matched = next(
                (candidate for candidate in candidates
                 if candidate.observed_track_id == preferred_track_id),
                None,
            )
            if matched is not None or fallback_reference is None:
                return matched
            nearby = [
                (candidate.residual(fallback_reference), candidate)
                for candidate in candidates
            ]
            nearby = [
                (residual, candidate) for residual, candidate in nearby
                if math.isfinite(residual)
                and residual <= fallback_maximum_residual_m
            ]
            if not nearby:
                return None
            if len(candidates) == 1:
                return nearby[0][1]
            metric = [
                item for item in nearby if item[1].ray_origin is None
            ]
            if not metric:
                return None
            return min(
                metric,
                key=lambda item: (item[0], -item[1].confidence, item[1].source_index),
            )[1]
        return max(candidates, key=lambda candidate: candidate.confidence)

    nearby = [
        (candidate.residual(predicted_position), candidate) for candidate in candidates
    ]
    nearby = [(residual, candidate) for residual, candidate in nearby
              if math.isfinite(residual) and residual <= maximum_residual_m]
    if not nearby:
        return None
    if preferred_track_id:
        for _, candidate in nearby:
            if candidate.observed_track_id == preferred_track_id:
                return candidate
        # In a crowd, require an unambiguous metric match; when a sole visible
        # person is in frame, allow their bearing ray to bridge brief depth loss.
        if len(nearby) != 1 or (
            nearby[0][1].ray_origin is not None and len(candidates) != 1
        ):
            return None
    return min(nearby, key=lambda item: (item[0], -item[1].confidence, item[1].source_index))[1]
