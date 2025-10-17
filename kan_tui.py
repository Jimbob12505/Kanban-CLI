#!/usr/bin/env python3
# kan_tui.py — Curses-based Kanban TUI (no external deps). Keyboard-first board with tags & dependencies.

import curses, curses.panel, sqlite3, os, datetime, textwrap, sys
from typing import List, Tuple, Optional
from datetime import datetime, date, UTC

DB = os.environ.get("KAN_DB", os.path.join(os.getcwd(), "kanban.db"))

SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS boards(id INTEGER PRIMARY KEY CHECK (id=1), name TEXT NOT NULL DEFAULT 'Default');
INSERT OR IGNORE INTO boards(id,name) VALUES(1,'Default');
CREATE TABLE IF NOT EXISTS columns(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, pos INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cards(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT, column_id INTEGER NOT NULL,
  due_date TEXT, github_link TEXT, created_at TEXT NOT NULL, completed_at TEXT,
  FOREIGN KEY(column_id) REFERENCES columns(id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS tags(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS card_tags(card_id INTEGER NOT NULL, tag_id INTEGER NOT NULL,
  PRIMARY KEY (card_id, tag_id),
  FOREIGN KEY(card_id) REFERENCES cards(id) ON DELETE CASCADE,
  FOREIGN KEY(tag_id) REFERENCES tags(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS dependencies(blocked_id INTEGER NOT NULL, blocker_id INTEGER NOT NULL,
  PRIMARY KEY(blocked_id, blocker_id),
  FOREIGN KEY(blocked_id) REFERENCES cards(id) ON DELETE CASCADE,
  FOREIGN KEY(blocker_id) REFERENCES cards(id) ON DELETE CASCADE,
  CHECK (blocked_id != blocker_id)
);
"""

DEFAULT_COLUMNS = ["Planned","In Progress","Testing","Completed","Closed"]

def connect():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def bootstrap(conn):
    with conn:
        conn.executescript(SCHEMA)
        c = conn.execute("SELECT COUNT(*) c FROM columns").fetchone()["c"]
        if c == 0:
            for i, n in enumerate(DEFAULT_COLUMNS, 1):
                conn.execute("INSERT INTO columns(name,pos) VALUES(?,?)", (n, i))

def is_done_column_name(n: str) -> bool:
    return n.lower() in ("completed","closed")

def is_done_column(conn, col_id: int) -> bool:
    n = conn.execute("SELECT name FROM columns WHERE id=?", (col_id,)).fetchone()["name"]
    return is_done_column_name(n)

def card_blockers(conn, card_id: int) -> List[sqlite3.Row]:
    return conn.execute("""
      SELECT c.*, columns.name col_name FROM dependencies d
      JOIN cards c ON c.id=d.blocker_id
      JOIN columns ON columns.id=c.column_id
      WHERE d.blocked_id=?""",(card_id,)).fetchall()

def dependency_cycle_exists(conn, blocked_id: int, blocker_id: int) -> bool:
    stack=[blocker_id]; seen=set()
    while stack:
        cur=stack.pop()
        if cur==blocked_id: return True
        if cur in seen: continue
        seen.add(cur)
        nxt=conn.execute("SELECT blocked_id FROM dependencies WHERE blocker_id=?", (cur,)).fetchall()
        stack.extend([r["blocked_id"] for r in nxt])
    return False

def upsert_tag(conn, name: str) -> int:
    try:
        with conn:
            return conn.execute("INSERT INTO tags(name) VALUES(?)",(name,)).lastrowid
    except sqlite3.IntegrityError:
        return conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()["id"]

def now_iso() -> str:
    # RFC3339-ish; keeps explicit Z for UTC
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")

def list_columns(conn) -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM columns ORDER BY pos").fetchall()

def list_cards_by_column(conn) -> dict:
    cols = list_columns(conn)
    data = {c["id"]: {"name": c["name"], "cards": []} for c in cols}
    rows = conn.execute("""
      SELECT cards.*, columns.name AS col_name FROM cards
      JOIN columns ON columns.id=cards.column_id
      ORDER BY columns.pos, cards.id
    """).fetchall()
    for r in rows:
        data[r["column_id"]]["cards"].append(r)
    return data

def card_tags(conn, card_id: int) -> List[str]:
    return [r["name"] for r in conn.execute("""
      SELECT t.name FROM tags t JOIN card_tags ct ON ct.tag_id=t.id
      WHERE ct.card_id=? ORDER BY t.name""",(card_id,)).fetchall()]

def set_tags(conn, card_id: int, add: List[str], rm: List[str]):
    with conn:
        for t in add:
            tid = upsert_tag(conn, t)
            conn.execute("INSERT OR IGNORE INTO card_tags(card_id,tag_id) VALUES(?,?)",(card_id, tid))
        for t in rm:
            row = conn.execute("SELECT id FROM tags WHERE name=?", (t,)).fetchone()
            if row:
                conn.execute("DELETE FROM card_tags WHERE card_id=? AND tag_id=?", (card_id, row["id"]))

def add_card(conn, title: str, description: str, column_id: int, due: Optional[str], link: Optional[str], tags: List[str]) -> int:
    if due:
        try: datetime.date.fromisoformat(due)
        except ValueError: raise ValueError("Invalid date (YYYY-MM-DD).")
    with conn:
        cid = conn.execute("""INSERT INTO cards(title,description,column_id,due_date,github_link,created_at)
                              VALUES(?,?,?,?,?,?)""",(title,description,column_id,due,link,now_iso())).lastrowid
        if tags:
            for t in tags:
                tid = upsert_tag(conn, t)
                conn.execute("INSERT OR IGNORE INTO card_tags(card_id,tag_id) VALUES(?,?)",(cid,tid))
    return cid

def update_card(conn, card_id: int, **fields):
    sets=[]; vals=[]
    for k,v in fields.items():
        if v is None: continue
        if k=="due_date" and v:
            datetime.date.fromisoformat(v)  # raises if bad
        sets.append(f"{k}=?"); vals.append(v)
    if not sets: return
    vals.append(card_id)
    with conn:
        conn.execute(f"UPDATE cards SET {', '.join(sets)} WHERE id=?", vals)

def move_card(conn, card_id: int, target_col_id: int):
    completed_at = None
    if is_done_column(conn, target_col_id): completed_at = now_iso()
    with conn:
        conn.execute("UPDATE cards SET column_id=?, completed_at=? WHERE id=?",(target_col_id, completed_at, card_id))

def add_dep(conn, blocked_id: int, blocker_id: int):
    if blocked_id==blocker_id: raise ValueError("A card cannot block itself.")
    if dependency_cycle_exists(conn, blocked_id, blocker_id):
        raise ValueError("Dependency would create a cycle.")
    with conn:
        conn.execute("INSERT OR IGNORE INTO dependencies(blocked_id,blocker_id) VALUES(?,?)",(blocked_id, blocker_id))

def rm_dep(conn, blocked_id: int, blocker_id: int):
    with conn:
        conn.execute("DELETE FROM dependencies WHERE blocked_id=? AND blocker_id=?",(blocked_id, blocker_id))

# ---------- TUI ----------
HELP = [
"Arrows / h j k l : Move  ◂/▸ column, ▴/▾ card",
"Enter            : View / edit card",
"a                : Add card",
"e                : Quick edit title",
"m                : Move card to another column",
"t                : Manage tags (+/-)",
"d                : Dependencies (add/remove)",
"/                : Filter by tag (toggle)",
"b                : Toggle show only BLOCKED",
"n, p            : Next/Prev column",
"g, G            : First/Last column",
"r                : Rename column",
"A                : Add column (to right)",
"R                : Reorder column (position)",
"DEL or x        : Delete card",
"q                : Quit",
]

class App:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        curses.curs_set(0)
        curses.use_default_colors()
        self.conn = connect()
        bootstrap(self.conn)

        self.columns: List[sqlite3.Row] = list_columns(self.conn)
        self.col_idx = 0
        self.card_idx_in_col = {} # col_id -> selected row
        for c in self.columns: self.card_idx_in_col[c["id"]] = 0

        self.filter_tag: Optional[str] = None
        self.blocked_only = False

    # ---- helpers ----
    def prompt(self, prompt: str, initial: str = "", maxlen: int = 200, allow_blank: bool = False) -> Optional[str]:
        h, w = self.stdscr.getmaxyx()
        win = curses.newwin(3, w, h - 3, 0)
        win.keypad(True)
        s = initial
        while True:
            win.erase(); win.border()
            msg = (prompt + " " + s)
            win.addnstr(1, 2, msg[-(w - 4):], max(1, w - 4))
            self.stdscr.refresh(); win.refresh()
            ch = win.getch()
            if ch in (10, 13):  # Enter
                if not s.strip() and not allow_blank:
                    # Treat empty as "cancel" for prompts that don't allow blanks
                    return None
                return s  # may be "" if allow_blank=True
            if ch in (27,):     # Esc
                return None
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                s = s[:-1] if s else s
                continue
            if 32 <= ch <= 126 and len(s) < maxlen:
                s += chr(ch)

    def info(self, msg: str, pause=False):
        # Write a status line safely on the last row (avoid bottom-right cell).
        h, w = self.stdscr.getmaxyx()
        safe_w = max(1, w - 1)  # never draw into bottom-right cell
        try:
            self.stdscr.attron(curses.A_REVERSE)
            # clear the line to avoid leftover characters when terminal shrinks
            self.stdscr.move(h - 1, 0)
            self.stdscr.clrtoeol()
            self.stdscr.addnstr(h - 1, 0, (msg[:safe_w]).ljust(safe_w), safe_w)
            self.stdscr.attroff(curses.A_REVERSE)
            self.stdscr.refresh()
        except curses.error:
            # If the terminal is comically small, just ignore drawing errors
            pass
        if pause:
            self.stdscr.getch()

    def confirm(self, msg: str) -> bool:
        ans = self.prompt(f"{msg} (y/N)")
        return (ans or "").lower().startswith("y")

    def sel_col(self): return self.columns[self.col_idx]
    def col_cards(self, col_id: int) -> List[sqlite3.Row]:
        all_data = list_cards_by_column(self.conn)
        cards = all_data[col_id]["cards"]
        # compute blocked flag
        blocked = set()
        for r in cards:
            bl = card_blockers(self.conn, r["id"])
            open_bl = any(not is_done_column_name(b["col_name"]) for b in bl)
            if open_bl: blocked.add(r["id"])
        # tag filter
        if self.filter_tag:
            cards = [c for c in cards if self.filter_tag in card_tags(self.conn, c["id"])]
        # blocked filter
        if self.blocked_only:
            cards = [c for c in cards if c["id"] in blocked]
        # store a side-channel flag
        for c in cards:
            c = dict(c)
        return cards

    # ---- draw ----
    def draw(self):
        self.stdscr.erase()
        h,w = self.stdscr.getmaxyx()
        top = 0
        header = " Kanban TUI  |  q: quit  |  ?: help  |  Filter: {}  |  Blocked-only: {} ".format(
            self.filter_tag or "—", "ON" if self.blocked_only else "OFF"
        )
        self.stdscr.addnstr(top, 0, header.ljust(w), w, curses.A_BOLD)
        top += 1
        self.stdscr.hline(top,0, curses.ACS_HLINE, w); top += 1

        cols = self.columns
        col_w = max(22, min(40, w // max(1,len(cols))))
        x = 0
        for i,c in enumerate(cols):
            # column title
            title = f"[{c['name']}]"
            attr = curses.A_BOLD | (curses.A_REVERSE if i==self.col_idx else 0)
            self.stdscr.addnstr(top, x, title.center(col_w-1), col_w-1, attr)

            # list cards
            cards = self.col_cards(c["id"])
            sel_idx = min(self.card_idx_in_col[c["id"]], max(0, len(cards)-1))
            self.card_idx_in_col[c["id"]] = sel_idx
            y = top+1
            for j,card in enumerate(cards):
                taglist = card_tags(self.conn, card["id"])
                blockers = card_blockers(self.conn, card["id"])
                is_blocked = any(not is_done_column_name(b["col_name"]) for b in blockers)
                line = f"#{card['id']} {card['title']}"
                if is_blocked: line += " [BLOCKED]"
                if card["due_date"]: line += f"  (Due {card['due_date']})"
                if taglist: line += "  [" + ",".join(taglist) + "]"
                attr = curses.A_NORMAL
                if i==self.col_idx and j==sel_idx:
                    attr |= curses.A_REVERSE | curses.A_BOLD
                self.stdscr.addnstr(y, x, line[:col_w-2], col_w-2, attr)
                y += 1
                # wrap description (small)
                if card["description"]:
                    desc = textwrap.shorten(card["description"].replace("\n"," "), width=col_w-4, placeholder="…")
                    self.stdscr.addnstr(y, x+2, desc[:col_w-4], col_w-4)
                    y += 1
                if y >= h-3: break

            # column separator
            for yy in range(top, h-2):
                if x+col_w-1 < w:
                    self.stdscr.vline(yy, x+col_w-1, curses.ACS_VLINE, 1)
            x += col_w

        # footer
        self.stdscr.hline(h - 3, 0, curses.ACS_HLINE, w)
        safe_w = max(1, w - 1)
        footer = " Arrows/hjkl: move • a:add • e:edit • m:move • t:tags • d:deps • /:filter • b:block-only • Enter:view "
        self.stdscr.addnstr(h - 2, 0, footer[:safe_w].ljust(safe_w), safe_w, curses.A_DIM)
        self.stdscr.refresh()

    # ---- actions ----
    def current_card(self) -> Optional[int]:
        c = self.sel_col()
        cards = self.col_cards(c["id"])
        if not cards: return None
        idx = self.card_idx_in_col[c["id"]]
        if idx < 0 or idx >= len(cards): return None
        return cards[idx]["id"]

    def view_edit_card(self):
        cid = self.current_card()
        if not cid: return
        card = self.conn.execute("""
          SELECT cards.*, columns.name col_name
          FROM cards JOIN columns ON columns.id=cards.column_id
          WHERE cards.id=?""",(cid,)).fetchone()
        tags = ", ".join(card_tags(self.conn, cid))
        blockers = card_blockers(self.conn, cid)
        blines = [f"#{b['id']} {b['title']} [{b['col_name']}]" for b in blockers] or ["(none)"]

        # simple pager
        content = [
            f"#{card['id']}  {card['title']}  [{card['col_name']}]",
            f"Due: {card['due_date'] or '—'}    Git: {card['github_link'] or '—'}",
            f"Tags: {tags or '—'}",
            "Blocked by:",
            *[f"  - {x}" for x in blines],
            "",
            "Description:",
            *(textwrap.wrap(card["description"] or "(none)", width=80))
        ]
        self.scroll_modal(content, title="Card Viewer — Enter: edit, ESC: close", on_enter=lambda: self.quick_edit(cid))

    def scroll_modal(self, lines: List[str], title: str, on_enter=None):
        h,w = self.stdscr.getmaxyx()
        win_h = min(h-4, max(10, len(lines)+4))
        win_w = min(w-4, max(40, max((len(s) for s in lines), default=40)+4))
        top = (h - win_h)//2; left = (w - win_w)//2
        win = curses.newwin(win_h, win_w, top, left); win.keypad(True)
        offset=0
        while True:
            win.erase(); win.border()
            win.addnstr(0,2, f" {title} ", win_w-4, curses.A_BOLD)
            view = lines[offset:offset+win_h-2]
            for i,line in enumerate(view, start=1):
                win.addnstr(i,2, line[:win_w-4], win_w-4)
            win.refresh()
            ch = win.getch()
            if ch in (27, ord('q')): break
            if ch in (10,13) and on_enter: on_enter()
            if ch in (curses.KEY_UP, ord('k')): offset=max(0,offset-1)
            if ch in (curses.KEY_DOWN, ord('j')): offset=min(max(0,len(lines)-(win_h-2)), offset+1)
            if ch in (curses.KEY_PPAGE,): offset=max(0,offset-(win_h-3))
            if ch in (curses.KEY_NPAGE,): offset=min(max(0,len(lines)-(win_h-2)), offset+(win_h-3))

    def add_card_action(self):
        c = self.sel_col()
        title = self.prompt("Title:")
        if not title: return
        desc = self.prompt("Description (optional):") or ""
        due  = self.prompt("Due (YYYY-MM-DD, optional):")
        link = self.prompt("GitHub link (optional):")
        tags = self.prompt("Tags comma-separated (optional):")
        tag_list = [t.strip() for t in tags.split(",")] if tags else []
        try:
            cid = add_card(self.conn, title, desc, c["id"], due or None, link or None, tag_list)
            self.info(f"Created card #{cid}")
        except Exception as e:
            self.info(f"Error: {e}", pause=True)

    def quick_edit(self, cid: int):
        cur = self.conn.execute("SELECT title,description,due_date,github_link FROM cards WHERE id=?", (cid,)).fetchone()
        title = self.prompt("Edit title:", cur["title"]) or cur["title"]
        desc  = self.prompt("Edit description (blank=keep):") or cur["description"]
        due   = self.prompt("Due (YYYY-MM-DD, empty=clear/skip):")
        link  = self.prompt("GitHub link (empty=clear/skip):")
        fields = {"title": title, "description": desc}
        if due is not None: fields["due_date"] = due if due else None
        if link is not None: fields["github_link"] = link if link else None
        try:
            update_card(self.conn, cid, **fields)
            self.info("Updated.")
        except Exception as e:
            self.info(f"Error: {e}", pause=True)

    def move_card_action(self):
        cid = self.current_card()
        if not cid: return
        names = [c["name"] for c in self.columns]
        name = self.prompt("Move to column (name):", self.sel_col()["name"])
        if not name: return
        row = self.conn.execute("SELECT id FROM columns WHERE name=?", (name,)).fetchone()
        if not row:
            self.info("No such column.", pause=True); return
        # warn on blockers
        bl = card_blockers(self.conn, cid)
        open_bl = [f"#{b['id']} {b['title']} [{b['col_name']}]" for b in bl if not is_done_column_name(b["col_name"])]
        if open_bl:
            self.info("Warning: blocked by " + "; ".join(open_bl))
        move_card(self.conn, cid, row["id"])
        # move selection to new column
        for i,c in enumerate(self.columns):
            if c["id"]==row["id"]:
                self.col_idx=i
                break

    def tag_action(self):
        cid = self.current_card()
        if not cid: return
        cur = ", ".join(card_tags(self.conn, cid))
        action = self.prompt("tags: +tag1,+tag2  OR  -tag1,-tag2 (current: "+(cur or "—")+")")
        if not action: return
        adds=[t[1:] for t in action.split(",") if t.strip().startswith("+")]
        rms =[t[1:] for t in action.split(",") if t.strip().startswith("-")]
        set_tags(self.conn, cid, adds, rms)
        self.info("Tags updated.")

    def deps_action(self):
        cid = self.current_card()
        if not cid: return
        choice = self.prompt("deps: 'add <blocker_id>' or 'rm <blocker_id>'")
        if not choice: return
        try:
            parts = choice.split()
            if len(parts)!=2: raise ValueError("format")
            op, bid = parts[0], int(parts[1])
            if op=="add":
                add_dep(self.conn, cid, bid)
                self.info(f"Added dep: #{cid} blocked by #{bid}")
            elif op=="rm":
                rm_dep(self.conn, cid, bid)
                self.info(f"Removed dep: #{cid} no longer blocked by #{bid}")
            else:
                raise ValueError("unknown op")
        except Exception as e:
            self.info(f"Error: {e}", pause=True)

    def filter_action(self):
        tag = self.prompt("Filter tag (empty to clear):", self.filter_tag or "", allow_blank=True)
        if tag is None:  # Esc = cancel
            return
        tag = tag.strip()
        self.filter_tag = tag if tag else None
        self.info(f"Filter: {self.filter_tag or 'cleared'}")


    def rename_col(self):
        c = self.sel_col()
        nn = self.prompt(f"Rename column '{c['name']}' to:")
        if not nn: return
        try:
            with self.conn: self.conn.execute("UPDATE columns SET name=? WHERE id=?", (nn, c["id"]))
            self.columns = list_columns(self.conn)
        except sqlite3.IntegrityError:
            self.info("Name exists.", pause=True)

    def add_column(self):
        name = self.prompt("New column name:")
        if not name: return
        with self.conn:
            maxpos = self.conn.execute("SELECT COALESCE(MAX(pos),0) m FROM columns").fetchone()["m"]
            self.conn.execute("INSERT INTO columns(name,pos) VALUES(?,?)", (name, maxpos+1))
        self.columns = list_columns(self.conn)
        self.col_idx = len(self.columns)-1

    def reorder_column(self):
        c = self.sel_col()
        pos_s = self.prompt(f"Move '{c['name']}' to position (1..N):")
        if not pos_s: return
        try:
            pos = max(1, int(pos_s))
            with self.conn:
                self.conn.execute("UPDATE columns SET pos=pos+1000")
                self.conn.execute("UPDATE columns SET pos=? WHERE id=?", (pos, c["id"]))
                rows = self.conn.execute("SELECT id FROM columns ORDER BY pos").fetchall()
                for i,r in enumerate(rows, start=1):
                    self.conn.execute("UPDATE columns SET pos=? WHERE id=?", (i, r["id"]))
            self.columns = list_columns(self.conn)
        except Exception as e:
            self.info(f"Error: {e}", pause=True)

    def delete_card(self):
        cid = self.current_card()
        if not cid: return
        if self.confirm(f"Delete card #{cid}?"):
            with self.conn: self.conn.execute("DELETE FROM cards WHERE id=?", (cid,))
            self.info("Deleted.")

    def help_overlay(self):
        self.scroll_modal(HELP, title="Help — shortcuts")

    # ---- main loop ----
    def run(self):
        while True:
            self.draw()
            ch = self.stdscr.getch()
            if ch in (ord('q'), 27): break
            if ch in (ord('?'), ord('h')-8): self.help_overlay()  # ctrl+h not needed; '?' works
            elif ch in (curses.KEY_RIGHT, ord('l'), ord('n')): self.col_idx = min(len(self.columns)-1, self.col_idx+1)
            elif ch in (curses.KEY_LEFT,  ord('h'), ord('p')): self.col_idx = max(0, self.col_idx-1)
            elif ch in (ord('g'),): self.col_idx = 0
            elif ch in (ord('G'),): self.col_idx = len(self.columns)-1
            elif ch in (curses.KEY_DOWN, ord('j')):
                c = self.sel_col(); cards = self.col_cards(c["id"])
                if cards: self.card_idx_in_col[c["id"]] = min(len(cards)-1, self.card_idx_in_col[c["id"]]+1)
            elif ch in (curses.KEY_UP, ord('k')):
                c = self.sel_col(); cards = self.col_cards(c["id"])
                if cards: self.card_idx_in_col[c["id"]] = max(0, self.card_idx_in_col[c["id"]]-1)
            elif ch in (10,13): self.view_edit_card()
            elif ch in (ord('a'),): self.add_card_action()
            elif ch in (ord('e'),): 
                cid = self.current_card()
                if cid: self.quick_edit(cid)
            elif ch in (ord('m'),): self.move_card_action()
            elif ch in (ord('t'),): self.tag_action()
            elif ch in (ord('d'),): self.deps_action()
            elif ch in (ord('/'),): self.filter_action()
            elif ch in (ord('b'),): self.blocked_only = not self.blocked_only
            elif ch in (ord('r'),): self.rename_col()
            elif ch in (ord('A'),): self.add_column()
            elif ch in (ord('R'),): self.reorder_column()
            elif ch in (curses.KEY_DC, ord('x')): self.delete_card()
            elif ch == curses.KEY_RESIZE: pass
            # refresh column list if structure changed
            self.columns = list_columns(self.conn)

def main(stdscr):
    app = App(stdscr); app.run()

if __name__ == "__main__":
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass

