"""Parse the official NBA injury report PDF.

The league publishes a new PDF every 15 minutes, all day, at a predictable URL
(`Injury-Report_YYYY-MM-DD_HH_MMAM.pdf`, time in US Eastern). The PDF is a
table: Game Date, Game Time, Matchup, Team, Player Name, Current Status,
Reason. Date, time, matchup and team are only printed on the first row of
their block, and long reasons wrap onto extra lines above and below the row,
so we parse word positions instead of plain text.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import datetime

from ..names import last_first_to_display
from ..teams import team_tricode

STATUSES = {"out", "doubtful", "questionable", "probable", "available"}
COLUMNS = ("date", "time", "matchup", "team", "player", "status", "reason")
# Header words that start each column, and fallback x positions (points) from
# the 2026-27 layout in case a page has no header row.
_HEADER_STARTS = {"Game Date": "date", "Game Time": "time", "Matchup": "matchup", "Team": "team",
                  "Player Name": "player", "Current Status": "status", "Reason": "reason"}
_DEFAULT_X = {"date": 23.0, "time": 119.0, "matchup": 200.0, "team": 264.0,
              "player": 425.0, "status": 585.0, "reason": 666.0}


@dataclass(slots=True)
class InjuryRow:
    game_date: str  # YYYY-MM-DD
    game_time_et: str  # "07:30"
    matchup: str  # "WAS@MIA"
    team: str | None  # tricode
    team_name: str
    player: str | None  # "Reece Beekman"; None for team-level rows
    status: str | None  # lower-case; None for team-level rows
    reason: str

    @property
    def key(self) -> str:
        who = self.player or "__team__"
        return f"{self.game_date}|{self.matchup}|{self.team or self.team_name}|{who}"


@dataclass(slots=True)
class InjuryReport:
    report_time: datetime | None  # naive, US Eastern, from the title line
    rows: list[InjuryRow] = field(default_factory=list)

    @property
    def matchups(self) -> set[tuple[str, str]]:
        return {(r.game_date, r.matchup) for r in self.rows}


def _columns_from_header(words) -> dict[str, float] | None:
    line = sorted((w for w in words if w["text"] in ("Game", "Matchup", "Team", "Player", "Current", "Reason")),
                  key=lambda w: w["x0"])
    if not line:
        return None
    top = line[0]["top"]
    same = [w for w in words if abs(w["top"] - top) < 2]
    if len(same) < 8:
        return None
    joined: dict[str, float] = {}
    ws = sorted(same, key=lambda w: w["x0"])
    i = 0
    while i < len(ws):
        one = ws[i]["text"]
        two = f"{one} {ws[i + 1]['text']}" if i + 1 < len(ws) else ""
        if two in _HEADER_STARTS:
            joined[_HEADER_STARTS[two]] = ws[i]["x0"]
            i += 2
        elif one in _HEADER_STARTS:
            joined[_HEADER_STARTS[one]] = ws[i]["x0"]
            i += 1
        else:
            i += 1
    return joined if len(joined) == len(COLUMNS) else None


def _column_of(x0: float, cols: dict[str, float]) -> str:
    best = "date"
    for name in COLUMNS:
        if x0 >= cols[name] - 4:
            best = name
    return best


def _join(parts: list[str]) -> str:
    return " ".join(" ".join(parts).split()).strip(" /")


def parse_report(pdf_bytes: bytes) -> InjuryReport:
    import pdfplumber  # imported lazily: only the news watcher needs it

    title_re = re.compile(r"Injury Report:\s*(\d\d/\d\d/\d\d)\s+(\d\d:\d\d\s*[AP]M)")
    report_time = None
    lines: list[dict] = []  # each: {"top": float, "page": int, cells: {col: [text]}}
    cols = dict(_DEFAULT_X)
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for pno, page in enumerate(pdf.pages):
            words = page.extract_words(x_tolerance=1.5, keep_blank_chars=False)
            header = _columns_from_header(words)
            header_top = None
            if header:
                cols = header
                header_top = min(w["top"] for w in words if w["text"] in ("Matchup", "Reason"))
            text_line = " ".join(w["text"] for w in words[:8])
            m = title_re.search(text_line)
            if m and report_time is None:
                report_time = datetime.strptime(f"{m.group(1)} {m.group(2).replace(' ', '')}", "%m/%d/%y %I:%M%p")
            for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
                if header_top is not None and w["top"] <= header_top + 2:
                    continue  # title and header
                if lines and lines[-1]["page"] == pno and abs(lines[-1]["top"] - w["top"]) < 2.5:
                    line = lines[-1]
                else:
                    line = {"top": w["top"], "page": pno, "cells": {}}
                    lines.append(line)
                line["cells"].setdefault(_column_of(w["x0"], cols), []).append(w["text"])

    def _text(line) -> str:
        return " ".join(w for col in COLUMNS for w in line["cells"].get(col, []))

    lines = [ln for ln in lines
             if not re.match(r"^(Injury Report:|Page \d+ of \d+$)", _text(ln))]

    # Anchor rows are lines with a status (player rows) or a NOT YET SUBMITTED
    # note (team rows). Other lines are wrapped reason text: attach each to the
    # nearest anchor on the same page.
    def is_anchor(line) -> bool:
        st = " ".join(line["cells"].get("status", [])).lower()
        rs = " ".join(line["cells"].get("reason", [])).upper()
        return st in STATUSES or "NOT YET SUBMITTED" in rs

    anchors = [i for i, ln in enumerate(lines) if is_anchor(ln)]
    extra: dict[int, list[tuple[float, list[str]]]] = {i: [] for i in anchors}
    for i, ln in enumerate(lines):
        if i in extra:
            continue
        same_page = [a for a in anchors if lines[a]["page"] == ln["page"]]
        if not same_page:
            continue
        a = min(same_page, key=lambda a: abs(lines[a]["top"] - ln["top"]))
        extra[a].append((ln["top"], ln["cells"].get("reason", [])))
        # carry block fields that sit on a wrapped line (rare) onto the anchor
        for col in ("date", "time", "matchup", "team", "player"):
            if ln["cells"].get(col) and not lines[a]["cells"].get(col):
                lines[a]["cells"][col] = ln["cells"][col]

    rows: list[InjuryRow] = []
    cur = {"date": "", "time": "", "matchup": "", "team": ""}
    for i in anchors:
        c = lines[i]["cells"]
        if c.get("date"):
            cur["date"] = datetime.strptime(c["date"][0], "%m/%d/%Y").strftime("%Y-%m-%d")
        if c.get("time"):
            cur["time"] = c["time"][0].replace("(ET)", "").strip()
        if c.get("matchup"):
            cur["matchup"] = c["matchup"][0]
        if c.get("team"):
            cur["team"] = " ".join(c["team"])
        parts = sorted(extra[i] + [(lines[i]["top"], c.get("reason", []))], key=lambda t: t[0])
        reason = _join([w for _, ws in parts for w in ws])
        status = " ".join(c.get("status", [])).lower() or None
        player = last_first_to_display(" ".join(c["player"])) if c.get("player") else None
        if status not in STATUSES:
            status, player = None, None
        rows.append(InjuryRow(
            game_date=cur["date"], game_time_et=cur["time"], matchup=cur["matchup"],
            team=team_tricode(cur["team"]), team_name=cur["team"], player=player,
            status=status, reason=reason,
        ))
    return InjuryReport(report_time=report_time, rows=rows)
