"""Override parameter defaults via environment variables & config files."""
import logging
import os
from functools import cache, partial, partialmethod
from inspect import signature
from pathlib import Path, PurePath
from types import NoneType, UnionType
from typing import Union, get_args, get_origin
from warnings import warn

from platformdirs import PlatformDirs

UNIONS = (Union, UnionType)
CONTAINERS = list, tuple, set, frozenset, dict, bytes, bytearray
NONES = frozenset(('none', 'null', ''))
TRUES = frozenset(('true', 'yes', 'on', '1', 'y', 't'))
FALSES = frozenset(('false', 'no', 'off', '0', 'n', 'f', ''))
log = logging.getLogger(__name__)


def read_config(fpath: PurePath) -> dict:
    log.debug("Reading: %s", fpath)
    ext = fpath.suffix.lower()[1:]
    if ext == 'toml':
        try:
            from tomllib import loads  # py>=3.11, yapf: disable
        except ModuleNotFoundError:
            from toml import loads
    elif ext in ('yaml', 'yml'):
        from yaml import safe_load as loads
    elif ext == 'json':
        from json import loads
    elif ext in ('ini', 'cfg'):
        from configparser import ConfigParser, Error
        parser = ConfigParser()
        try:
            parser.read_string(fpath.read_text())
        except Error as exc:
            warn(f"Skipping invalid config: {fpath}: {exc}", UserWarning, stacklevel=2)
            return {}
        res = {sec: dict(parser.items(sec)) for sec in parser.sections() if sec.count('.') == 0}
        for sec in parser.sections():
            if sec.count('.') == 1:
                parent, child = sec.split('.', 1)
                res.setdefault(parent, {}).setdefault(child, {}).update(parser.items(sec))
            elif sec.count('.') > 1:
                warn(f"Skipping nested section: {sec}", UserWarning, stacklevel=2)
        return res
    else:
        raise TypeError(f"Unsupported config filetype: {fpath}")

    return loads(fpath.read_text()) or {} # e.g. empty yaml -> `None`


@cache
def _defaults(name: str, app: str, func: str) -> tuple:
    """config, env"""
    conf = PlatformDirs(name, False)
    overrides = {}
    log.debug("Searching in pyproject.toml::tool.%s", name)
    if (fpath := Path("pyproject.toml")).is_file():
        try:
            cfg = read_config(fpath).get('tool', {}).get(name, {})
            overrides.update(cfg)
            if app in cfg:
                overrides.update(cfg[app])
            if func in cfg:
                overrides.update(cfg[func])
            if app in cfg and func in cfg[app]:
                overrides.update(cfg[app][func])
        except Exception as exc:
            log.debug("Exception ignored: %s", exc)
    for pth, base in (
        (conf.site_config_path, name),
        (conf.site_config_path, app),
        (conf.user_config_path, name),
        (conf.user_config_path, app),
        (Path("."), name),
    ):
        if not base:
            continue
        log.debug("Searching in %s/%s.*", pth, base)
        for ext in ('cfg', 'ini', 'json', 'yml', 'yaml', 'toml'):
            if (fpath := pth / f"{base}.{ext}").is_file():
                try:
                    cfg = read_config(fpath)
                    overrides.update(cfg)
                    if base == name:
                        # app.func.a,func.a,app.a,a
                        if app in cfg:
                            overrides.update(cfg[app])
                        if func in cfg:
                            overrides.update(cfg[func])
                        if app in cfg and func in cfg[app]:
                            overrides.update(cfg[app][func])
                    elif base == app:
                        # func.a,a
                        if func in cfg:
                            overrides.update(cfg[func])
                except Exception as exc:
                    log.debug("Exception ignored: %s", exc)
    if app:
        prefixes = name, f"{name}_{app}", f"{name}_{func}", f"{name}_{app}_{func}"
    else:
        prefixes = name, f"{name}_{func}"
    env = {}
    for prefix in prefixes:
        prefix = prefix.upper() + "_"
        log.debug("Looking for variables: %s*", prefix)
        env.update(
            (k[len(prefix):].lower(), v) for k, v in os.environ.items() if k.startswith(prefix))
    return overrides, env


def get_defaults(name: str, app: str, func: str) -> dict:
    """In-memory (functools.cache) of overrides extracted from config files & env vars."""
    config, env = _defaults(name, app, func)
    return {**config, **env}


get_defaults.cache_clear = _defaults.cache_clear


def cast(value, typ):
    """`typ(value)` but:
    - supports word-like str conversion to `bool` and `None`
    - passes non-`str` `value`s (e.g. already parsed upstream)
    """
    if typ is None or typ is NoneType:
        if value is None or (isinstance(value, str) and value.strip().lower() in NONES):
            return None
        raise TypeError(f"{typ}: {value}")
    base = get_origin(typ) or typ        # `list[int]` -> `list`
    if isinstance(base, type):
        if isinstance(value, base):      # already parsed (e.g. config file)
            return value
        if issubclass(base, CONTAINERS): # would mangle `str`s char-by-char
            raise TypeError(f"{typ}: unparseable; use `types={{'param_name': ast.literal_eval}}`")
    if not isinstance(value, str):
        return typ(value)
    if typ is bool:
        if (val := value.strip().lower()) in TRUES:
            return True
        if val in FALSES:
            return False
        raise TypeError(f"{typ}: {val}")
    return typ(value)


def _iter_union_types(typ):
    return get_args(typ) if get_origin(typ) in UNIONS else (typ,)


def _candidate_types(param, types, key):
    if param.annotation is not param.empty: # typehints
        yield from _iter_union_types(param.annotation)
    if param.default is not param.empty:    # type of default value
        yield type(param.default)
    try:
        fallback = types[key]               # `types` fallback (maybe a `defaultdict`)
    except KeyError:
        return
    yield from _iter_union_types(fallback)


def envwrap(name: str, app: str = "", types: dict | None = None, is_method=False,
            convert_config=True):
    """Function decorator overriding default arguments.

    Precedence (descending):
    - call (`func(a=3)`)
    - environment (`NAME_APP_FUNC_A=2`, `NAME_FUNC_A=2`, `NAME_APP_A=2`, `NAME_A=2`)
        - `UPPER_CASE` env vars -> `lower_case` param names
        - other cases aren't supported because Windows ignores case
    - config file:
        - ./`{name}.{toml,yaml,yml,json,ini,cfg}::{app.func.a,func.a,app.a,a}`
        - platformdirs.{user,site}_config_path(name, False)/
            - `{app}.{toml,yaml,yml,json,ini,cfg}::{func.a,a}`
            - `{name}.{toml,yaml,yml,json,ini,cfg}::{app.func.a,func.a,app.a,a}`
        - ./`pyproject.toml::tool.name.{app.func.a,func.a,app.a,a}`
    - signature (`def foo(a=1)`)

    Typecasting precedence (descending):
    - if `convert_config=False`: unconverted config file value
    - typehint
    - default value's type
    - `types[...]`
    - unconverted

    Parameters
    ----------
    name:
        Configuration name.
    app:
        Application name.
    types:
        Fallback mappings `{'param_name': type, ...}` if types cannot be
        inferred from function signature.
        Consider using `types=collections.defaultdict(lambda: ast.literal_eval)`.
    is_method:
        Whether to use `functools.partialmethod`. If (default: False) use `functools.partial`.
    convert_config:
        Whether (default: True) to typecast config file values (see precedence above).

    Examples
    --------
    >>> os.environ.update(dict(FOO_A="7", FOO_TEST_A="42", FOO_C="1337"))
    >>> from envwrap import envwrap
    >>> @envwrap("FOO")
    >>> def test(a=1, b=2, c=3):
    ...     print(f"received: a={a}, b={b}, c={c}")
    ...
    >>> test(c=99)
    received: a=42, b=2, c=99

    """
    if types is None:
        types = {}
    if name[-1] == "_":
        name = name[:-1]
        warn("Trailing underscore in `name` is automatic", DeprecationWarning, stacklevel=2)

    part = partialmethod if is_method else partial

    def wrap(func):
        params = signature(func).parameters
        config, env = _defaults(name, app, func.__name__)
        # ignore unknown params
        overrides = {k: v for k, v in {**config, **env}.items() if k in params}
        log.debug("Loaded overrides for %s: %s", func.__name__, overrides)
        # infer overrides' `type`s
        for k, value in overrides.items():
            if not convert_config and k not in env:
                log.debug("Keeping config %s=%r unconverted", k, value)
                continue
            for typ in _candidate_types(params[k], types, k):
                try:
                    overrides[k] = cast(value, typ)
                except Exception:
                    log.debug("Failed to convert %s to %s", value, typ)
                else:
                    break
            else:  # keep unconverted (`str` or config type)
                log.debug("Keeping %s=%r unconverted", k, value)
        log.debug("Typed overrides: %s", overrides)
        return part(func, **overrides)

    return wrap
