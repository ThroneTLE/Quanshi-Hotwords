"""Offline, review-only glossary builder for speech recognition. Python 3.10+."""
import argparse
import collections
import datetime as dt
import hashlib
import json
import re
import secrets
import sqlite3
import unicodedata
from pathlib import Path

import sys
import subprocess

ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent / "local"
HAN = r"[\u3400-\u9fff]"
TERM = re.compile(r"[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9\u3400-\u9fff+._#-]{1,29}")
SENSITIVE = re.compile(
    r"@|://|www\.|[\\/]|\d{7,}|(?:\d[ -]*){8}|[a-zA-Z0-9_-]{24,}|"
    r"密码|口令|密钥|私钥|验证码|令牌|账号|帐号|身份证|手机号|银行卡|住址|"
    r"password|passwd|token|secret|api[ _-]?key|bearer|sk-|AKIA", re.I)
STOP = set("这个 那个 今天 昨天 明天 我们 他们 你们 一个 可以 然后 需要 可能 如果 因为 所以 还是 现在 这里 就是 已经 怎么 问题 起来 一下 比较 进行 一些 时候 什么 还有 但是 应该".split())
EDGE = set("的是了在和把这那你我他她它与有于到啊呀么呢吗请并就都给被也还要从再很将对")

def norm(s):
    return unicodedata.normalize("NFKC", s).strip()

def term(s):
    s = norm(s)
    if not TERM.fullmatch(s) or SENSITIVE.search(s) or not re.search(r"[a-zA-Z\u3400-\u9fff]", s):
        raise ValueError("词条需为 2～30 字，不能含空格、分隔符、纯数字或疑似敏感内容")
    return s

def candidates(text):
    # Count at most once per entry, not once per repeated token.
    result = set()
    for m in re.finditer(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9+_.#-]{1,22}", text):
        t = m[0].rstrip(".-")
        if len(t) >= 2 and (any(c.isupper() for c in t) or any(c.isdigit() for c in t)):
            result.add(t)
    for span in re.findall(HAN + "+", text):
        for i in range(len(span)):
            for n in range(2, min(6, len(span) - i) + 1):
                t = span[i:i+n]
                if t not in STOP and t[0] not in EDGE and t[-1] not in EDGE and len(set(t)) > 1:
                    result.add(t)
    return result

def connect(path=ROOT):
    path.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(path / "words.sqlite3")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY,value TEXT);
      CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS hits(word TEXT, day TEXT, n INTEGER,
          PRIMARY KEY(word,day));
      CREATE TABLE IF NOT EXISTS review(word TEXT PRIMARY KEY, state TEXT,
          topics TEXT, variants TEXT);
    """)
    with db:
        db.execute("INSERT OR IGNORE INTO config VALUES('salt',?)", (secrets.token_hex(16),))
    return db

def review(db, word, topics="", variants="", reject=False):
    word = term(word)
    def fields(s):
        return ",".join(dict.fromkeys(term(v) for v in re.split("[,，、]", s) if v.strip()))
    topics, variants = fields(topics), fields(variants)
    if bool(topics) != bool(variants):
        raise ValueError("主题和易错写法请同时填入或同时留空")
    if word.casefold() in {x.casefold() for x in variants.split(",")}:
        raise ValueError("易错写法不能包含正确词本身")
    if len(topics) > 150 or len(variants) > 150:
        raise ValueError("主题或易错写法过长")
    with db:
        db.execute("INSERT OR REPLACE INTO review VALUES(?,?,?,?)",
                   (word, "blocked" if reject else "accepted", topics, variants))
        if reject:
            db.execute("DELETE FROM hits WHERE word=?", (word,))

def ingest(db, day, lines):
    day = dt.date.fromisoformat(day).isoformat()
    salt = bytes.fromhex(db.execute("SELECT value FROM config WHERE key='salt'").fetchone()[0])
    result = collections.Counter()
    with db:
        for line in lines:
            s = norm(line)
            if not s:
                continue
            if len(s) > 500 or SENSITIVE.search(s):
                result["skipped"] += 1
                continue
            key = hashlib.blake2b((day+"\n"+s).encode(), key=salt, digest_size=20).hexdigest()
            if not db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (key,)).rowcount:
                result["duplicates"] += 1
                continue
            result["new"] += 1
            db.executemany("""INSERT INTO hits(word,day,n)
                SELECT ?,?,1 WHERE NOT EXISTS
                (SELECT 1 FROM review WHERE word=? AND state='blocked')
                ON CONFLICT(word,day) DO UPDATE SET n=n+1""",
                [(w, day, w) for w in candidates(s)])
    return result

def sync(db, path=ROOT):
    folder = path / "inbox"
    folder.mkdir(exist_ok=True, parents=True)
    result = collections.Counter()
    for f in sorted(folder.glob("????-??-??.txt")):
        if f.is_symlink() or not f.is_file() or f.resolve().parent != folder.resolve():
            continue
        try:
            if f.stat().st_size > 2_000_000:
                raise ValueError
            result.update(ingest(db, f.stem, f.read_text(encoding="utf-8-sig").splitlines()))
        except (ValueError, OSError):
            result["invalid_files"] += 1
    return result

def ranked(db, today=None):
    today = today or dt.date.today()
    start = today - dt.timedelta(days=59)
    rows = db.execute("""SELECT word,day,n FROM hits WHERE day BETWEEN ? AND ?
        AND word NOT IN (SELECT word FROM review)""", (start.isoformat(), today.isoformat()))
    words = collections.defaultdict(dict)
    for word, day, n in rows:
        words[word][day] = n
    out = []
    for w, counts in words.items():
        days, total = len(counts), sum(counts.values())
        if days < 2 and (not w.isascii() or total < 3):
            continue
        points = sum(min(n, 3) * 2 ** (-(today-dt.date.fromisoformat(d)).days/14)
                     for d, n in counts.items())
        out.append((w, days, total, round(points, 3)))
    # Suppress shorter Chinese fragments with identical day-by-day counts.
    hidden = set()
    for w, *_ in out:
        if not w.isascii():
            for i in range(len(w)):
                for j in range(i+2, len(w)+1):
                    part = w[i:j]
                    if part != w and words.get(part) == words[w]:
                        hidden.add(part)
    return sorted((r for r in out if r[0] not in hidden),
                  key=lambda r: (-r[3], -r[1], -len(r[0]), r[0]))

def accepted(db):
    return db.execute("SELECT word,topics,variants FROM review WHERE state='accepted' ORDER BY word").fetchall()

def export(db, path=ROOT):
    rows = accepted(db)
    glossary = ",".join(w for w, _, _ in rows)
    if len(glossary)>2000:
        raise ValueError("词库超过工程的 2000 字符上限，请精简已确认词")
    rules = "\n".join("|".join((t,w,v)) for w,t,v in rows if t)
    data = dict(glossary=glossary, term_rules=rules)
    folder = path / "export"
    folder.mkdir(exist_ok=True, parents=True)
    for name, value in {**data, "hotwords": json.dumps(data, ensure_ascii=False, indent=2)}.items():
        dest = folder / (name + (".json" if name=="hotwords" else ".txt"))
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(value, encoding="utf-8")
        tmp.replace(dest)
    return folder


def gui(db, smoke=False):
    import tkinter as tk
    from tkinter import ttk, messagebox
    import os
    def open_folder(path):
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
    app = tk.Tk()
    app.title("Quanshi Hotwords · 个人热词库")
    app.geometry("900x690")
    app.minsize(760,600)
    main = ttk.Frame(app, padding=14)
    main.pack(fill="both",expand=True)
    status = tk.StringVar()
    ttk.Label(main,text="把你确认过的最终文本输入下方，每条一句。只在本机统计，确认后才会导出。").pack(anchor="w")
    box = tk.Text(main, height=4, wrap="word",font=("Microsoft YaHei UI",11))
    box.pack(fill="x",pady=5)
    bar = ttk.Frame(main)
    bar.pack(fill="x")
    ttk.Label(bar,textvariable=status).pack(side="right")
    tabs=ttk.Notebook(main)
    tabs.pack(fill="both",expand=True,pady=8)
    trees=[]
    for name,cols in [("待确认",["词条","出现天数","不同记录","近期得分"]),
                      ("已确认",["正确词","触发主题","易错写法"]),
                      ("已忽略",["忽略词"])]:
        pane=ttk.Frame(tabs)
        tabs.add(pane,text=name)
        tree=ttk.Treeview(pane,columns=cols,show="headings",height=9,selectmode="browse")
        for col in cols:
            tree.heading(col,text=col)
            tree.column(col,width=165,stretch=True)
        sc=ttk.Scrollbar(pane,command=tree.yview)
        tree.configure(yscrollcommand=sc.set)
        sc.pack(fill="y",side="right")
        tree.pack(fill="both",expand=True)
        trees.append(tree)
    fields=[tk.StringVar() for _ in range(3)]
    for label,v in zip(["正确词","触发主题（可选）","易错写法（可选）"],fields):
        row=ttk.Frame(main)
        row.pack(fill="x",pady=2)
        ttk.Label(row,text=label,width=21).pack(side="left")
        ttk.Entry(row,textvariable=v).pack(fill="x",expand=True)
    ttk.Label(main,text="示例：正确词「香橙派」，主题「小智,开发板」，易错写法「江城派,香城派」。主题与易错写法须成对填写。").pack(anchor="w",pady=5)
    def reload():
        for tree,rows in zip(trees,[ranked(db)[:400],accepted(db),db.execute(
                "SELECT word FROM review WHERE state='blocked' ORDER BY word").fetchall()]):
            tree.delete(*tree.get_children())
            for row in rows:
                tree.insert("","end",values=row)
    def select(event):
        tree=event.widget
        if tree.selection():
            items=tree.item(tree.selection()[0],"values")
            if tree!=trees[1]:items=(items[0],"","")
            for v,entry in zip(fields,items):
                v.set(entry)
    for tree in trees:
        tree.bind("<<TreeviewSelect>>",select)
    def stats(r):
        status.set(f"新增 {r['new']}  重复 {r['duplicates']}  跳过 {r['skipped']}  异常文件 {r['invalid_files']}")
    def add():
        stats(ingest(db,dt.date.today().isoformat(),box.get("1.0","end").splitlines()))
        box.delete("1.0","end")
        reload()
    def scan(auto=False):
        r=sync(db)
        if not auto or r["new"] or r["invalid_files"]:
            stats(r)
            reload()
    def decide(ignore=False):
        w,t,v=[f.get() for f in fields]
        try:
            review(db,w,"" if ignore else t,"" if ignore else v,ignore)
        except ValueError as e:
            messagebox.showerror("请检查词条",str(e));return
        status.set("已忽略" if ignore else "已确认，等待导出")
        reload()
        for f in fields:f.set("")
    def save():
        try:
            folder=export(db)
            status.set("已导出到本机")
            open_folder(folder)
        except (ValueError,OSError) as e:
            messagebox.showerror("导出失败",str(e))
    def poll():
        try:
            scan(True)
        finally:
            app.after(60000,poll)
    def buttons(parent,items):
        for text,action in items:
            ttk.Button(parent,text=text,command=action).pack(side="left",padx=3)
    buttons(bar,[("统计输入",add),("更新收件夹",scan),("打开收件夹",lambda:open_folder(ROOT/"inbox"))])
    bottom=ttk.Frame(main);bottom.pack(fill="x")
    buttons(bottom,[("确认或更新",decide),("忽略此词",lambda:decide(True)),("导出已确认词库",save)])
    scan()
    app.after(60000,poll)
    if smoke:
        app.after(300, app.destroy)
    app.mainloop()

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",nargs="?",default="gui",choices=["gui","sync","export","smoke"])
    args=parser.parse_args()
    db=connect()
    try:
        if args.command in ("gui","smoke"):
            gui(db, smoke=args.command=="smoke")
        elif args.command=="sync":
            print(dict(sync(db)))
        else:
            print(export(db))
    finally:
        db.close()

