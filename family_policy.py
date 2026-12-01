"""Conservative KS-LE-6 family identifiers for campaign revisions.

The known commercial code scheme is NNskle06[-vN]. An unrelated scheme
must be reviewed rather than guessed. Catalog membership, exact selected
addons and fresh cart evidence are still mandatory before a purchase.
"""
import re

PLAN_PATTERN = re.compile(r"[0-9]{2}skle06(?:-v[0-9]+)?\Z")
RAM_PATTERN = re.compile(r"ram-128g(?:-[a-z0-9]+)+\Z")
STORAGE_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


def family_plan(code):
    return isinstance(code, str) and bool(PLAN_PATTERN.fullmatch(code))


def family_fqn(fqn):
    if not isinstance(fqn, str) or len(fqn) > 250:
        return False
    parts = fqn.split(".")
    return (len(parts) == 3 and family_plan(parts[0])
            and bool(RAM_PATTERN.fullmatch(parts[1]))
            and bool(STORAGE_PATTERN.fullmatch(parts[2])))


def discover_plans(catalog):
    if not isinstance(catalog, dict) or not isinstance(catalog.get("plans"), list) or not catalog["plans"]:
        raise ValueError("Invalid or empty public Eco catalog")
    return {p["planCode"] for p in catalog["plans"] if isinstance(p, dict)
            and family_plan(p.get("planCode"))}
