"""Static paper-only guard: runtime Python must not call exchange order endpoints."""
import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parent
FORBIDDEN_ORDER_PATHS = (
    "/fapi/v1/order",
    "/fapi/v1/batchOrders",
    "/fapi/v1/algoOrder",
    "/fapi/v1/conditional/order",
    "/dapi/v1/order",
    "/dapi/v1/batchOrders",
    "/api/v3/order",
    "/api/v3/batchOrders",
    "/sapi/v1/margin/order",
)

FORBIDDEN_ORDER_CALLS = {
    "futures_create_order",
    "futures_create_test_order",
    "futures_create_batch_order",
    "futures_place_batch_order",
    "futures_modify_order",
    "futures_modify_batch_order",
    "futures_cancel_order",
    "futures_cancel_all_open_orders",
    "futures_cancel_batch_order",
    "futures_create_algo_order",
    "futures_modify_algo_order",
    "futures_cancel_algo_order",
    "futures_cancel_all_algo_open_orders",
    "futures_create_conditional_order",
    "create_test_order",
    "create_oco_order",
    "create_margin_order",
    "create_margin_oco_order",
}


def _called_name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def test_runtime_source_has_no_exchange_order_submission_calls():
    violations = []
    excluded_parts = {
        ".git", "__pycache__", ".venv", "venv", "node_modules",
    }
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if any(part in excluded_parts for part in relative.parts):
            continue
        if path.name.startswith(("test_", "tests")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and any(path_fragment in node.value for path_fragment in FORBIDDEN_ORDER_PATHS)):
                violations.append(f"{relative}:{node.lineno}: Binance order endpoint path")
            if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ORDER_CALLS:
                violations.append(f"{relative}:{node.lineno}: reference to {node.attr}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in FORBIDDEN_ORDER_CALLS:
                    violations.append(f"{relative}:{node.lineno}: call to {node.func.id}")
                if (node.func.id == "getattr" and len(node.args) >= 2
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value in FORBIDDEN_ORDER_CALLS):
                    violations.append(
                        f"{relative}:{node.lineno}: getattr(..., {node.args[1].value})"
                    )
    assert not violations, "Paper-only runtime contains exchange order calls:\n" + "\n".join(violations)


class PaperOnlyStaticGuardTests(unittest.TestCase):
    def test_runtime_source_has_no_exchange_order_submission_calls(self):
        test_runtime_source_has_no_exchange_order_submission_calls()


if __name__ == "__main__":
    unittest.main(verbosity=2)
