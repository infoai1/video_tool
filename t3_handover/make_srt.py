"""Turn a translation in drafts/ into a YouTube caption file in out/, and check it.

    python3 make_srt.py YOUTUBE_ID

drafts/YOUTUBE_ID.en.txt has one passage per line: START END English|English|English
START and END are copied from transcripts/YOUTUBE_ID.txt; "|" starts a new caption.
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).parent


def stamp(t):
    m = round(t * 1000)
    return f"{m//3600000:02}:{m//60000%60:02}:{m//1000%60:02},{m%1000:03}"


def rows(text):
    w = text.split()
    if len(text) <= 42 or len(w) < 2:
        return [text]
    return min(([" ".join(w[:k]), " ".join(w[k:])] for k in range(1, len(w))), key=lambda a: max(map(len, a)))


def build(vid):
    def read(p):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                s, e, t = line.strip().split(" ", 2)
                yield float(s), float(e), t
    source = list(read(HERE / "transcripts" / f"{vid}.txt"))
    draft = list(read(HERE / "drafts" / f"{vid}.en.txt"))
    starts, ends = {s for s, _, _ in source}, {e for _, e, _ in source}
    problems, cues, last = [], [], 0
    for s, e, text in draft:
        if s < last or e <= s:
            problems.append(f"{s}: passages overlap or are out of order")
        if s not in starts or e not in ends:
            problems.append(f"{s} {e}: these times are not in the transcript")
        last = e
        parts = [p.strip() for p in text.split("|")]
        total, t = sum(len(p) + 8 for p in parts), s
        for p in parts:
            n = t + (e - s) * (len(p) + 8) / total
            cues.append([t, n, p])
            t = n
    for s, e, text in source:
        if len(text) > 12 and not any(a <= s and e <= b for a, b, _ in draft):
            problems.append(f"{s}: passage not translated: {text[:50]}")
    for i, c in enumerate(cues):
        nxt = cues[i + 1][0] if i + 1 < len(cues) else c[1] + 1
        c[1] = min(c[1] + (1 if nxt - c[1] > .1 else 0), nxt, c[0] + 8)
        d = max(c[1] - c[0], .001)
        if len(c[2]) / d > 21:
            problems.append(f"{stamp(c[0])}: too fast to read, shorten it: {c[2]}")
        if d < .9:
            problems.append(f"{stamp(c[0])}: on screen under 0.9 seconds: {c[2]}")
        if max(map(len, rows(c[2]))) > 42:
            problems.append(f"{stamp(c[0])}: too long, split it with |: {c[2]}")
    out = HERE / "out" / f"{vid}.en.srt"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(f"{i}\n{stamp(a)} --> {stamp(b)}\n" + "\n".join(rows(t)) + "\n"
                             for i, (a, b, t) in enumerate(cues, 1)), encoding="utf-8")
    print(f"{len(cues)} captions written to {out}")
    print("\n".join(problems) or "No problems found by the program. This does not check the meaning.")
    return not problems


if __name__ == "__main__":
    sys.exit(0 if build(sys.argv[1]) else 1)
