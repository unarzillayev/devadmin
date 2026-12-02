import subprocess
import sys

from devadmin.adapters.base import FieldType

CORE_MODULES = ["devadmin.adapters.base", "devadmin.history.diff", "devadmin.history", "devadmin.history.service", "devadmin.history.render", "devadmin.core.site", "devadmin.core.listing", "devadmin.core.forms", "devadmin.core.values", "devadmin.core.undo", "devadmin.auth", "devadmin.auth.session", "devadmin.auth.csrf", "devadmin.auth.login", "devadmin.auth.ip", "devadmin.web.app"]


def test_core_packages_do_not_import_tortoise():
    code = (
        "import sys, devadmin, devadmin.adapters.base;"
        "import importlib;"
        "[importlib.import_module(m) for m in sys.argv[1:]];"
        "assert not any(n == 'tortoise' or n.startswith('tortoise.') for n in sys.modules)"
    )
    result = subprocess.run([sys.executable, "-c", code, *CORE_MODULES], capture_output=True)
    assert result.returncode == 0, result.stderr


def test_field_types_cover_the_spec():
    assert {t.value for t in FieldType} == {
        "int", "decimal", "float", "str", "text", "bool", "date", "datetime",
        "time", "enum", "json", "uuid", "fk", "m2m", "unsupported",
    }
