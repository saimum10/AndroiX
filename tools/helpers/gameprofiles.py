# AndroiX (gaming Phase 3): key mapping profiles, one JSON file each in ~/.config/androix/games/.
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile

from tools.helpers import inputcfg

FORMAT = "androix-game-profile"
SIZE_MAX = 64 * 1024
BACKUP = "previous-mapping"
MAPPING = ("joystick", "look", "mouse", "move", "keys", "labels") + inputcfg.GAME_SPEEDS


class ProfileError(inputcfg.InputError):
    pass


def folder(environ=None):
    return os.path.join(os.path.dirname(inputcfg.config_path(environ)), "games")


def check_name(name):
    if not isinstance(name, str) or not 0 < len(name) <= 64 or name != name.strip() or name.startswith(".") \
            or "/" in name or not name.isprintable():
        raise ProfileError("a profile name is 1 to 64 characters, without '/' and not starting with '.'")
    return name


def check_package(package):
    if package and not (isinstance(package, str) and len(package) <= 255
                        and all(c.isascii() and (c.isalnum() or c in "._") for c in package)):
        raise ProfileError("bad package name (example: com.example.game)")
    return package or ""


def check_game(game):
    """Strict (unlike inputcfg.load): a wrong value in an imported file is an error, not silently dropped."""
    try:
        out = {}
        if "joystick" in game:
            out["joystick"] = inputcfg.check_joystick(game["joystick"])
        if "look" in game:
            out["look"] = inputcfg.check_look(game["look"])
        for name in inputcfg.GAME_SPEEDS:
            if name in game:
                out[name] = inputcfg.check_speed(game[name])
        if "mouse" in game:
            out["mouse"] = inputcfg.check_mouse(game["mouse"])
        for key, check in (("keys", inputcfg.check_game_key), ("move", inputcfg.check_move),
                           ("labels", inputcfg.check_label)):
            if key in game:
                out[key] = {n: check(n, v) for n, v in game[key].items()}
        return out
    except (TypeError, AttributeError):
        raise ProfileError("the file is not a valid key map")


def mapping(game):
    return {k: v for k, v in game.items() if k in MAPPING and v != {}}


def _path(name, environ=None):
    return os.path.join(folder(environ), check_name(name) + ".json")


def names(environ=None):
    try:
        files = os.listdir(folder(environ))
    except OSError:
        return []
    return sorted((f[:-5] for f in files if f.endswith(".json") and not f.startswith(".")), key=str.lower)


def _parse(path):
    try:
        with open(path, "rb") as f:
            raw = f.read(SIZE_MAX + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= SIZE_MAX else None
    except OSError as e:
        raise ProfileError("cannot read {}: {}".format(path, e.strerror))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or data.get("format") != FORMAT or data.get("version") != 1:
        raise ProfileError("{} is not an AndroiX game profile".format(path))
    return {"name": data.get("name"), "package": check_package(data.get("package")),
            "game": check_game(data.get("game"))}


def _dump(path, name, package, game):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".profile.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"format": FORMAT, "version": 1, "name": name, "package": package, "game": game}, f,
                      indent=2, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read(name, environ=None):
    if not os.path.exists(_path(name, environ)):
        raise ProfileError("no profile '{}'".format(name))
    return dict(_parse(_path(name, environ)), name=name)


def for_package(package, environ=None):
    for name in names(environ):
        try:
            if package and read(name, environ)["package"] == package:
                return name
        except inputcfg.InputError:
            continue
    return None


def write(name, game, package="", overwrite=True, environ=None):
    """A package belongs to one profile: saving it here takes it from the others."""
    path, package = _path(name, environ), check_package(package)
    game = check_game(mapping(game))
    if not overwrite and os.path.exists(path):
        raise ProfileError("profile '{}' already exists".format(name))
    os.makedirs(folder(environ), exist_ok=True)
    owner = for_package(package, environ)
    while owner and owner != name:
        _dump(_path(owner, environ), owner, "", read(owner, environ)["game"])
        owner = for_package(package, environ)
    _dump(path, name, package, game)


def _set_active(old, new, environ=None):
    cfg = inputcfg.load(environ)
    if cfg["game"].get("profile") == old:
        cfg["game"]["profile"] = new
        if new is None:
            del cfg["game"]["profile"]
        inputcfg.save(cfg, environ)


def rename(old, new, environ=None):
    data = read(old, environ)
    if os.path.exists(_path(new, environ)):
        raise ProfileError("profile '{}' already exists".format(new))
    _dump(_path(new, environ), new, data["package"], data["game"])
    os.unlink(_path(old, environ))
    _set_active(old, new, environ)


def delete(name, environ=None):
    read_path = _path(name, environ)
    if not os.path.exists(read_path):
        raise ProfileError("no profile '{}'".format(name))
    os.unlink(read_path)
    _set_active(name, None, environ)


def export(name, path, environ=None):
    data = read(name, environ)
    try:
        _dump(path, name, data["package"], data["game"])
    except OSError as e:
        raise ProfileError("cannot write {}: {}".format(path, e.strerror))


def import_file(path, name=None, environ=None):
    """Never overwrites: a taken name gets a number, a taken package stays where it is."""
    data = _parse(path)
    base = check_name(name or data["name"])
    new, n = base, 2
    while os.path.exists(_path(new, environ)):
        new, n = "{} {}".format(base[:60], n), n + 1
    write(new, data["game"], "" if for_package(data["package"], environ) else data["package"], environ=environ)
    return new


def apply(game, name=None, environ=None):
    """Makes `game` the mapping in use. Returns the messages for a running bridge.
    A mapping that is not stored in any profile is kept as 'previous-mapping' first."""
    cfg = inputcfg.load(environ)
    old, active = mapping(cfg["game"]), cfg["game"].get("profile")
    game = check_game(mapping(game))
    if old and old != game and active != name:
        try:
            stored = read(active, environ)["game"] if active else None
        except inputcfg.InputError:
            stored = None
        if stored != old:
            write(BACKUP, old, environ=environ)
    cfg["game"] = dict(game, profile=name) if name else game
    inputcfg.save(cfg, environ)
    return ["set game-map default"] + ["set {} {}".format(*p) for p in inputcfg.game_settings(game)]
