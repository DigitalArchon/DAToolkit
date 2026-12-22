"""DAToolkit - gated AI diagnostic console."""

# First, before anything else is imported: every entry point (the `datoolkit` command, `python -m datoolkit` as
# AppRun runs it, the WinRM console and the askpass helper, each `-m datoolkit...`) imports the package first. No
# telemetry of any kind, and nothing that can turn it on (no_telemetry.py, the module every DA app shares).
from . import no_telemetry

no_telemetry.seal()

__version__ = "1.0.0rc2"
