# AndroiX (gaming Phase 3): what the key mapping editor edits, without any GTK.
# SPDX-License-Identifier: GPL-3.0-or-later
# Positions are percent of the Android window; the joystick radius is percent of its height.
from tools.helpers import inputcfg

JOYSTICK, LOOK = "joystick", "look"


def expand(game):
    """A stored map (only the differences) as the full map the editor shows."""
    keys = dict(inputcfg.GAME_DEFAULT_KEYS, **game.get("keys", {}))
    move = dict(inputcfg.GAME_MOVE, **game.get("move", {}))
    return {"joystick": list(game.get("joystick", inputcfg.GAME_JOYSTICK)),
            "look": list(game.get("look", inputcfg.GAME_LOOK)),
            "keys": {n: list(p) for n, p in keys.items() if p is not None},
            "move": {d: list(n) for d, n in move.items()},
            "labels": dict(game.get("labels", {})),
            "sensitivity": game.get("sensitivity", 100), "pointer-speed": game.get("pointer-speed", 100),
            "mouse": game.get("mouse", "touch")}


def compact(full):
    base, game = expand({}), {}
    for key in ("joystick", "look", "sensitivity", "pointer-speed", "mouse"):
        if full[key] != base[key]:
            game[key] = full[key]
    keys = {n: p for n, p in full["keys"].items() if p != base["keys"].get(n)}
    keys.update({n: None for n in base["keys"] if n not in full["keys"]})
    move = {d: n for d, n in full["move"].items() if n != base["move"][d]}
    labels = {n: t for n, t in full["labels"].items() if t and n in full["keys"]}
    for key, value in (("keys", keys), ("move", move), ("labels", labels)):
        if value:
            game[key] = value
    return game


def markers(full):
    """(id, text, x, y) of everything that can be dragged."""
    out = [(JOYSTICK, "Move") + tuple(full["joystick"][:2])]
    if full["mouse"] == "touch":
        out.append((LOOK, "Camera") + tuple(full["look"]))
    for name, pos in sorted(full["keys"].items()):
        label = full["labels"].get(name)
        short = name.replace("mouse-", "M-")
        out.append((name, "{} · {}".format(short, label) if label else short) + tuple(pos))
    return out


def move_to(full, ident, x, y):
    pos = [round(min(100.0, max(0.0, v)), 1) for v in (x, y)]
    pos = [int(v) if v == int(v) else v for v in pos]
    if ident == JOYSTICK:
        full["joystick"][:2] = pos
    elif ident == LOOK:
        full["look"] = pos
    elif ident in full["keys"]:
        full["keys"][ident] = pos


def hit(full, px, py, width, height, radius=22):
    """The marker nearest to the pixel (px, py), or None. A button wins over the big stick circle."""
    best, distance = None, None
    for ident, _text, x, y in markers(full):
        d = ((x * width / 100 - px) ** 2 + (y * height / 100 - py) ** 2) ** 0.5
        reach = max(radius, full["joystick"][2] * height / 100) if ident == JOYSTICK else radius
        d_rank = d + (radius if ident == JOYSTICK else 0)
        if d <= reach and (distance is None or d_rank < distance):
            best, distance = ident, d_rank
    return best


def add_key(full, name):
    if name in full["keys"]:
        return
    if any(name in n for n in full["move"].values()):
        raise inputcfg.InputError("'{}' moves the joystick; take it out of the joystick keys first".format(name))
    x = 50
    while [x, 50] in full["keys"].values() and x < 95:
        x += 5
    full["keys"][name] = [x, 50]


def set_move(full, direction, text):
    names = inputcfg.check_move(direction, text.replace(",", " ").split())
    taken = [n for n in names if n in full["keys"]]
    if taken:
        raise inputcfg.InputError("'{}' is a button; remove the button first".format(taken[0]))
    full["move"][direction] = names
