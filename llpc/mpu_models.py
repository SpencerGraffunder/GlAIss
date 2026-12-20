#!/usr/bin/env python3
"""mpu model registry — ONE source of truth for everything behind llama-swap.

Reads llama-swap's own config (~/llama-swap/config.yaml) and derives the
model -> {unit, port, aliases, siblings} mapping that every other helper uses:

    waitroom.py          fail-open port per model, queue identity
    unit-keepalive.sh    which siblings to eject, which port to wait for
    port-guard.py        sibling + port + readiness gates (ExecStartPre)
    drain-gate.py        which engine port to probe (ExecStop)
    keep-default-warm.sh hands-off unit list, warm target
    slot-watchdog.py     text-unit list, model -> unit (no default model)

ADDING A MODEL = one `models.<Name>` entry in config.yaml plus its systemd
unit. Nothing else carries a list of models or units, so nothing else needs
an edit: eject lists, backstops and the swap queue all pick it up on their
next run. `python3 mpu_models.py check` fails loudly if a catalog entry does
not look like a unit-keepalive model (that mismatch is how models go invisible
to the backstops).

Derivation rules live here, not in config.yaml, so llama-swap's schema stays
untouched (it rejects nothing today, but its config is not ours to extend):
    unit      argv token immediately after `unit-keepalive.sh` in `cmd`
    port      the port in `proxy`
    text      capabilities.out contains "text"
    siblings  every other group member in groups.<g>.members
"""
import json
import os
import sys
from urllib.parse import urlparse

CONFIG = os.environ.get(
    "LLPC_MODELS_CONFIG", "/home/graffunder/llama-swap/config.yaml")
GUARD_DIR = os.environ.get(
    "LLPC_GUARD_DIR", "/home/graffunder/llama-swap/guards")
KEEPALIVE = "unit-keepalive.sh"


class RegistryError(RuntimeError):
    pass


class Model:
    __slots__ = ("name", "aliases", "unit", "port", "poll", "text",
                 "unlisted", "context", "check_endpoint", "siblings")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}

    def __repr__(self):
        return f"<Model {self.name!r} unit={self.unit} port={self.port}>"


class Registry:
    def __init__(self, models, order):
        self.models = models          # canonical name -> Model
        self.order = order            # config order, stable
        self._by_unit = {m.unit: m for m in models.values() if m.unit}

    # ---- lookups -------------------------------------------------------
    def resolve(self, name):
        """Canonical name for a model name or alias (case-insensitive), or None."""
        if not name:
            return None
        if name in self.models:
            return name
        low = name.casefold()
        for cid, m in self.models.items():
            if cid.casefold() == low:
                return cid
            if any(a.casefold() == low for a in m.aliases):
                return cid
        return None

    def get(self, name):
        cid = self.resolve(name)
        return self.models[cid] if cid else None

    def by_unit(self, unit):
        return self._by_unit.get(unit)

    def unit(self, name):
        m = self.get(name)
        return m.unit if m else None

    def port(self, name_or_unit):
        """Engine port for a model name/alias or a unit name, or None."""
        m = self.get(name_or_unit) or self.by_unit(name_or_unit)
        return m.port if m else None

    def model_for_unit(self, unit):
        m = self.by_unit(unit)
        return m.name if m else None

    def text_models(self):
        return [self.models[n] for n in self.order if self.models[n].text]

    def media_models(self):
        return [self.models[n] for n in self.order if not self.models[n].text]

    def text_units(self):
        return [m.unit for m in self.text_models() if m.unit]

    def all_units(self):
        return [m.unit for n, m in self.models.items() if m.unit]

    def siblings(self, unit):
        """Every OTHER swap member's unit: the eject list for this one."""
        return [m.unit for n, m in self.models.items()
                if m.unit and m.unit != unit]

    def guard(self, unit):
        """Optional per-unit start gate: {"ready_file": ..., "require_dir": ...}."""
        path = os.path.join(GUARD_DIR, f"{unit}.json")
        try:
            with open(path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as e:
            raise RegistryError(f"{path}: {e}")


def _parse_model(name, spec):
    problems = []
    cmd = spec.get("cmd") or ""
    argv = cmd.split()
    unit = poll = None
    idx = [i for i, a in enumerate(argv) if os.path.basename(a) == KEEPALIVE]
    if idx:
        i = idx[0]
        if len(argv) > i + 1:
            unit = argv[i + 1]
        if len(argv) > i + 2 and argv[i + 2].isdigit():
            poll = argv[i + 2]
    if not unit:
        problems.append(f"cmd must be '<path>/{KEEPALIVE} <unit> [poll-s]'")
    proxy = spec.get("proxy") or ""
    port = urlparse(proxy).port if proxy else None
    if not port:
        problems.append("proxy must be an http://127.0.0.1:<port> URL")
    if problems:
        raise RegistryError(
            f"model {name!r} cannot be understood: " + "; ".join(problems) +
            " — every catalog model must be a unit-keepalive model so the "
            "backstops and the swap queue can see it")
    caps = (spec.get("capabilities") or {})
    out = [str(x).lower() for x in (caps.get("out") or [])]
    aliases = [str(a) for a in (spec.get("aliases") or [])]
    return Model(
        name=name,
        aliases=aliases,
        unit=unit,
        port=int(port),
        poll=int(poll or 5),
        text=("text" in out),
        unlisted=bool(spec.get("unlisted")),
        context=spec.get("context"),
        check_endpoint=spec.get("checkEndpoint"),
        siblings=None,
    )


def load(path=None):
    path = path or os.environ.get("LLPC_MODELS_CONFIG") or CONFIG
    try:
        import yaml
    except Exception as e:            # pragma: no cover - env problem
        raise RegistryError(f"PyYAML missing: {e}")
    try:
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise RegistryError(f"config not found: {path}")
    except Exception as e:
        raise RegistryError(f"{path}: {e}")
    raw = cfg.get("models") or {}
    if not isinstance(raw, dict) or not raw:
        raise RegistryError(f"{path}: no models section")
    models, order = {}, []
    for name, spec in raw.items():
        m = _parse_model(name, spec or {})
        m.siblings = [u for u in (spec or {}).get("siblings") or []]
        models[name] = m
        order.append(name)
    reg = Registry(models, order)
    return reg


def check(reg=None):
    """Sanity invariants every consumer relies on. Raises RegistryError."""
    reg = reg or load()
    seen = {}
    for name in reg.order:
        m = reg.models[name]
        if not m.unit:
            raise RegistryError(f"{name}: no unit")
        if m.unit in seen:
            raise RegistryError(
                f"{name}: unit {m.unit} already used by {seen[m.unit]}")
        seen[m.unit] = name
        if m.port in seen:
            pass
    ports = {}
    for name in reg.order:
        m = reg.models[name]
        if m.port in ports:
            raise RegistryError(
                f"port {m.port} used by both {ports[m.port]} and {name} — "
                "every engine needs its own port so a health probe can never "
                "be answered by the wrong engine")
        ports[m.port] = name
    texts = reg.text_models()
    if not texts:
        raise RegistryError("no text model in the catalog")
    return reg


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(json.dumps({"models": [m.as_dict() for m in load().models.values()]},
                         indent=2, default=str))
        return 0
    cmd = argv[0]
    try:
        reg = check(load())
        if cmd == "check":
            print(f"ok: {len(reg.models)} models, "
                  f"{len(reg.text_models())} text, ports "
                  + ",".join(str(m.port) for m in reg.models.values()))
            return 0
        if cmd == "text-units":
            print(" ".join(reg.text_units()))
            return 0
        if cmd == "all-units":
            print(" ".join(reg.all_units()))
            return 0
        if cmd == "units":
            print(" ".join(reg.all_units()))
            return 0
        if cmd == "first-text":
            texts = reg.text_models()
            print(texts[0].name if texts else "")
            return 0
        if cmd == "names":
            print(" | ".join(reg.order))
            return 0
        if cmd == "siblings":
            print(",".join(reg.siblings(argv[1])))
            return 0
        if cmd == "unit":
            print(reg.unit(argv[1]) or "")
            return 0
        if cmd == "port":
            print(reg.port(argv[1]) or "")
            return 0
        if cmd == "model-of-unit":
            print(reg.model_for_unit(argv[1]) or "")
            return 0
        if cmd == "model-json":
            m = reg.get(argv[1])
            print(json.dumps(m.as_dict() if m else {}, default=str))
            return 0
        if cmd == "json":
            print(json.dumps({n: reg.models[n].as_dict() for n in reg.order},
                             indent=2, default=str))
            return 0
        if cmd == "guard":
            print(json.dumps(reg.guard(argv[1])))
            return 0
    except RegistryError as e:
        print(f"registry error: {e}", file=sys.stderr)
        return 2
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
