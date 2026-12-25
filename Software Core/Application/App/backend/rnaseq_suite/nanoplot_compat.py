"""Run the installed NanoPlot entry point with its qualified legacy renderer."""
import importlib.metadata
import logging
import os
from pathlib import Path
import sys


class LegacyChromeProbe(logging.Filter):
    def filter(self, record):
        if str(record.msg).startswith("Plotly could not fetch or find Chrome automatically.") and record.args and "Kaleido v1.0.0" in str(record.args[0]):
            record.levelno = logging.INFO
            record.levelname = "INFO"
            record.msg = "NanoPlot uses the bundled Kaleido 0.2.1 static renderer; a separate Chrome download is not required."
            record.args = ()
        return True


def main():
    tool_python = Path(sys.prefix) / "bra-nanoplot" / "bin" / "python"
    if tool_python.is_file():
        os.execv(str(tool_python), [str(tool_python), __file__, *sys.argv[1:]])
    try:
        legacy = importlib.metadata.version("kaleido") == "0.2.1" and importlib.metadata.version("plotly").split(".")[0] == "6" and importlib.metadata.version("NanoPlot") == "1.46.2"
    except importlib.metadata.PackageNotFoundError:
        legacy = False
    # shortcut: NanoPlot1.46.2 probes a Kaleido1-only API; requalify on a renderer upgrade.
    if legacy:
        logging.getLogger().addFilter(LegacyChromeProbe())
    entry = next(item for item in importlib.metadata.distribution("NanoPlot").entry_points if item.name == "NanoPlot")
    sys.argv[0] = "NanoPlot"
    return entry.load()()


if __name__ == "__main__":
    raise SystemExit(main())
