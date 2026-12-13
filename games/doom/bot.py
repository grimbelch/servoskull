"""Steer the Doom player from live ViZDoom state, two game tics per decision."""

import math
from typing import NamedTuple

from .routes import ROUTES

TICS = 2
TIC_RATE = 35


class Player(NamedTuple):
    position_x: float
    position_y: float
    angle: float
    velocity_x: float
    velocity_y: float
    health: float
    armor: float
    killcount: float
    itemcount: float
    secretcount: float
    selected_weapon_ammo: float
    selected_weapon: float


def _limit(n, cap):
    return max(-cap, min(n, cap))


def _bearing(dx, dy, angle):
    return (angle - math.degrees(math.atan2(dy, dx)) + 180) % 360 - 180


class Pilot:
    def __init__(self, level):
        self.route = ROUTES[level][1]
        # Central Processing has a timed door that closes for 30 seconds.
        self.stall_limit = 35 if level == 6 else 12
        self.arena_start = None
        self.arena_tic = None
        self.index = 0
        self.last_use = -100
        self.last_progress = 0
        self.best_distance = math.inf
        self.enemy = ""

    def blocked(self, tic):
        return (tic - self.last_progress > self.stall_limit * TIC_RATE
                or (self.arena_tic is not None and tic - self.arena_tic > 120 * TIC_RATE))

    def action(self, p: Player, labels, tic, objects=()):
        x, y = p.position_x, p.position_y
        while True:
            dx, dy = self.route[self.index][0] - x, self.route[self.index][1] - y
            dist = math.hypot(dx, dy)
            marker = self.route[self.index][2:]
            switch = marker == ("use",)
            in_arena = marker == ("arena",)
            if in_arena and self.arena_start is None:
                self.arena_start, self.arena_tic = self.index, tic
            bosses = [o for o in objects if o.name == "BaronOfHell"] if in_arena else []
            if switch or self.index == len(self.route) - 1 or dist > (24 if in_arena else 19):
                break
            self.index += 1
            # Circle the central platform until the exit opens, then leave from the north.
            if in_arena and self.route[self.index][2:] != marker:
                if bosses:
                    self.index = self.arena_start
                else:
                    self.arena_tic = None
            self.best_distance = math.inf
        if dist < self.best_distance - 5:
            self.best_distance = dist
            self.last_progress = tic
        stalled = tic - self.last_progress
        turn = _bearing(dx, dy, p.angle)
        speed = min(6.0, dist / 7)
        attack = False
        self.enemy = ""
        targets = [o for o in labels if o.object_category == "Monster"]
        if bosses:
            target = min(bosses, key=lambda o: math.hypot(o.position_x - x, o.position_y - y))
            self.enemy = target.name
            turn = _bearing(target.position_x - x, target.position_y - y, p.angle)
            speed = 6.5
            attack = bool(targets) and abs(turn) < 6
        elif targets and stalled < 90:
            target = min(targets, key=lambda o: math.hypot(o.object_position_x - x, o.object_position_y - y))
            self.enemy = target.object_name
            turn = _bearing(target.object_position_x - x, target.object_position_y - y, p.angle)
            attack = abs(turn) < 6
            speed *= 1.4 if self.enemy == "BaronOfHell" else 0.35
        elif abs(turn) > 55:
            speed = 0

        # A press (not a held button) opens a door, calls a lift or uses the exit.
        press = switch and dist < 44 and abs(turn) < 12
        use = not self.enemy and abs(turn) < 30 and (stalled >= 6 or press) and tic - self.last_use > 45
        if use:
            self.last_use = tic
            if press:
                self.index += 1
                self.best_distance = math.inf

        # Compensate for momentum, including when looking away from the route.
        yaw = _limit(turn / TICS, 6)
        heading = math.radians(p.angle - yaw * (TICS + 1) / 2)
        c, s = math.cos(heading), math.sin(heading)
        ax = 12 * speed * dx / max(1, dist) - 9 * p.velocity_x
        ay = 12 * speed * dy / max(1, dist) - 9 * p.velocity_y
        forward = _limit(ax * c + ay * s, 40)
        right = _limit(ax * s - ay * c, 40)
        jump = marker == ("jump",) and dist < 85
        return [forward, right, yaw, int(attack), int(jump), int(use)]
