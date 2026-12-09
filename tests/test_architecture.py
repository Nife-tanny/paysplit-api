"""Guards the provider-agnostic design (Scope Appendix B).

Only app/providers/ may import a concrete adapter (didit, paystack, ...).
The split engine, ledger, scheduler and API code must go through the ports
and the region router. If someone adds `from app.providers.paystack import ...`
to the ledger, this test fails the build.
"""

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
ADAPTER_MODULES = {
    "app.providers.didit",
    "app.providers.paystack",
    "app.providers.flutterwave",
    "app.providers.flutterwave_v4",
    "app.providers.brevo",
}
VENDOR_SDKS = {
    "paystack",
    "paystackapi",
    "pypaystack",
    "didit",
    "rave_python",
    "flutterwave",
    "brevo",
    "sib_api_v3_sdk",
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_core_code_never_imports_a_provider_adapter() -> None:
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        if "providers" in path.relative_to(APP_DIR).parts:
            continue
        for name in _imports(path):
            if name in ADAPTER_MODULES or name.split(".")[0] in VENDOR_SDKS:
                offenders.append(f"{path.relative_to(APP_DIR)} imports {name}")
    assert offenders == []


def test_ledger_and_wallets_do_not_depend_on_any_provider_code() -> None:
    """Stricter for money code: not even the provider ports. The ledger only knows accounts and amounts."""
    for module in ("services/ledger.py", "services/wallets.py", "models/ledger.py", "models/wallet.py"):
        imported = _imports(APP_DIR / module)
        assert not [name for name in imported if name.startswith("app.providers")], module
