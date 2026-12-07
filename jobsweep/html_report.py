"""Build the OneBoard-styled HTML report from a sweep JSON file.

    .venv/bin/python -m jobsweep.html_report SWEEP_JSON OUT_DIR [--inline]

Writes OUT_DIR/index.html (the page, a copy of report_page.html) and
OUT_DIR/data.json (the sweep, unchanged). The page fetch()es data.json, so the
weekly update only needs to replace data.json. With --inline the data is
embedded instead, for opening the file straight from disk (file:// cannot fetch).

The page does all rendering itself; this module deliberately adds no logic, so
what the page shows is exactly what the sweep decided.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

TEMPLATE = Path(__file__).with_name("report_page.html")


def build(sweep_json: Path, out_dir: Path, inline: bool = False) -> Path:
    data = json.loads(Path(sweep_json).read_text())  # fail loudly on a bad file
    out_dir.mkdir(parents=True, exist_ok=True)
    page = TEMPLATE.read_text()
    if inline:
        # "</" escaped so a title containing "</script>" cannot close the tag.
        blob = json.dumps(data).replace("</", "<\\/")
        page = page.replace(
            "</body>",
            f'<script type="application/json" id="sweep-data">{blob}</script>\n</body>',
            1,
        )
        # The data block must precede the main script, which reads it at load.
        main_at = page.index("<script>\n{")
        data_tag = page[page.index('<script type="application/json"'):page.index("</body>")]
        page = page.replace(data_tag, "", 1)
        page = page[:main_at] + data_tag + page[main_at:]
    else:
        shutil.copyfile(sweep_json, out_dir / "data.json")
    out = out_dir / "index.html"
    out.write_text(page)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sweep_json", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--inline", action="store_true", help="embed data for file:// viewing")
    args = parser.parse_args(argv)
    print(build(args.sweep_json, args.out_dir, args.inline))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
