"""Pre-market report (sent before 09:15): daily chart trend, RSI, pivot levels, global cues and the news mood.

Everything here is a rough read of public data, not a forecast. Pure functions, so it can be tested offline.
"""
import io
import math

GLOBAL = [("S&P 500 fut", "ES=F"), ("Nasdaq fut", "NQ=F"), ("Nikkei", "^N225"), ("Hang Seng", "^HSI"),
          ("Crude (WTI)", "CL=F"), ("USD/INR", "USDINR=X")]


def ema(v, n):
    out, e, k = [], None, 2 / (n + 1)
    for x in v:
        e = x if e is None else e + k * (x - e)
        out.append(e)
    return out


def rsi(v, n=14):
    if len(v) <= n:
        return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = v[i] - v[i - 1]
        g, l = g + max(d, 0), l + max(-d, 0)
    g, l = g / n, l / n
    for i in range(n + 1, len(v)):
        d = v[i] - v[i - 1]
        g, l = (g * (n - 1) + max(d, 0)) / n, (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def round_lvl(x, step):
    return round(x / step) * step if step else x


def analyse(days, step=50):
    """days: daily candles [{t,o,h,l,c}], oldest first, the last one = yesterday's full session."""
    if len(days) < 30:
        return None
    c = [d["c"] for d in days]
    y = days[-1]
    e20, e50 = ema(c, 20)[-1], ema(c, 50)[-1]
    e200 = ema(c, 200)[-1] if len(c) >= 200 else None
    r = rsi(c)
    p = (y["h"] + y["l"] + y["c"]) / 3                         # classic floor pivots from yesterday
    r1, s1 = 2 * p - y["l"], 2 * p - y["h"]
    r2, s2 = p + (y["h"] - y["l"]), p - (y["h"] - y["l"])
    hi20, lo20 = max(d["h"] for d in days[-20:]), min(d["l"] for d in days[-20:])
    score = 0
    why = []
    if y["c"] > e20 > e50:
        score += 2; why.append("price above 20 & 50-day EMA (uptrend)")
    elif y["c"] < e20 < e50:
        score -= 2; why.append("price below 20 & 50-day EMA (downtrend)")
    else:
        why.append("price between the 20 and 50-day EMA (no clear trend)")
    a20, a50 = ema(c, 20), ema(c, 50)                       # the 20 / 50-day EMA cross: the main daily signal
    cross = None
    for k in range(1, min(15, len(c) - 1) + 1):
        if (a20[-k] > a50[-k]) != (a20[-k - 1] > a50[-k - 1]):
            cross = (1 if a20[-k] > a50[-k] else -1, k - 1)
            break
    if cross:
        score += 2 * cross[0]
        ago = "today" if cross[1] == 0 else f"{cross[1]} day{'s' if cross[1] > 1 else ''} ago"
        why.append(f"EMA 20 crossed {'ABOVE' if cross[0] > 0 else 'BELOW'} EMA 50 {ago} "
                   f"({'bullish' if cross[0] > 0 else 'bearish'} cross)")
    else:
        gap = (e20 / e50 - 1) * 100
        why.append(f"EMA 20 {'above' if gap > 0 else 'below'} EMA 50 by {abs(gap):.1f}% (no cross in 15 days)")
    if e200 is not None:
        score += 1 if y["c"] > e200 else -1
        why.append(f"{'above' if y['c'] > e200 else 'below'} the 200-day EMA")
    if r is not None:
        if r >= 70:
            score -= 1; why.append(f"RSI {r:.0f} overbought: pullback risk")
        elif r <= 30:
            score += 1; why.append(f"RSI {r:.0f} oversold: bounce chance")
        elif r >= 55:
            score += 1; why.append(f"RSI {r:.0f} bullish zone")
        elif r <= 45:
            score -= 1; why.append(f"RSI {r:.0f} bearish zone")
        else:
            why.append(f"RSI {r:.0f} neutral")
    chg = (y["c"] / days[-2]["c"] - 1) * 100
    body = y["c"] - y["o"]
    why.append(f"yesterday {chg:+.2f}% ({'green' if body >= 0 else 'red'} candle)")
    return {"close": y["c"], "high": y["h"], "low": y["l"], "chg": chg, "rsi": r, "e20": e20, "e50": e50, "e200": e200,
            "pivot": p, "r1": r1, "r2": r2, "s1": s1, "s2": s2, "hi20": hi20, "lo20": lo20, "score": score, "why": why,
            "step": step}


def verdict(chart_score, news_score, global_pct):
    """Combine the daily chart, the news mood and overnight global moves into one bias."""
    s = chart_score + (1 if news_score >= 2 else -1 if news_score <= -2 else 0) + \
        (1 if global_pct is not None and global_pct >= 0.4 else -1 if global_pct is not None and global_pct <= -0.4 else 0)
    if s >= 3:
        return s, "🟢 BULLISH", "buy dips near support; CE side favoured"
    if s >= 1:
        return s, "🟢 MILDLY BULLISH", "CE side only after a break above resistance"
    if s <= -3:
        return s, "🔴 BEARISH", "sell rallies near resistance; PE side favoured"
    if s <= -1:
        return s, "🔴 MILDLY BEARISH", "PE side only after a break below support"
    return s, "⚪ SIDEWAYS", "range day likely: wait for a clear break of the levels"


def scenarios(a):
    st = a["step"]
    f = lambda x: f"{round_lvl(x, st):,.0f}"
    up = sorted([(a["r2"], "R2"), (a["hi20"], "20-day high")])
    dn = sorted([(a["s2"], "S2"), (a["lo20"], "20-day low")], reverse=True)
    up = [f"{f(v)} ({n})" for v, n in up if v > a["r1"]]
    dn = [f"{f(v)} ({n})" for v, n in dn if v < a["s1"]]
    return [f"⬆️ Above <b>{f(a['r1'])}</b> (R1): next " + (", then ".join(up) or "new highs"),
            f"⬇️ Below <b>{f(a['s1'])}</b> (S1): next " + (", then ".join(dn) or "new lows"),
            f"↔️ Between {f(a['s1'])} and {f(a['r1'])}: range, pivot {f(a['pivot'])}"]


def chart_png(days, a, title):
    """Daily candles (last 30) with EMA 20/50, pivot levels and the 'if it crosses' arrows."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    d = days[-30:]
    c = [x["c"] for x in days]
    e20, e50 = ema(c, 20)[-30:], ema(c, 50)[-30:]
    fig, (ax, axr) = plt.subplots(2, 1, figsize=(11, 6.6), dpi=110, gridspec_kw={"height_ratios": [4, 1]}, sharex=True)
    fig.patch.set_facecolor("#0f1218")
    for x in (ax, axr):
        x.set_facecolor("#0f1218")
        x.tick_params(colors="#c9ced8", labelsize=8)
        for sp in x.spines.values():
            sp.set_color("#2a2f3a")
        x.grid(color="#1a1f2a", lw=0.6)
    for i, k in enumerate(d):
        up = k["c"] >= k["o"]
        col = "#26a69a" if up else "#ef5350"
        ax.plot([i, i], [k["l"], k["h"]], color=col, lw=0.9)
        ax.add_patch(plt.Rectangle((i - 0.33, min(k["o"], k["c"])), 0.66, max(abs(k["c"] - k["o"]), 1e-6), color=col))
    xs = range(len(d))
    ax.plot(xs, e20, color="#00e5ff", lw=1, label="EMA 20")
    ax.plot(xs, e50, color="#ba68c8", lw=1, label="EMA 50")
    n = len(d)
    st = a["step"]
    for key, col, lab in (("r2", "#ff1744", "R2"), ("r1", "#ff8a80", "R1"), ("pivot", "#ffd54f", "Pivot"),
                          ("s1", "#69f0ae", "S1"), ("s2", "#00e676", "S2")):
        v = a[key]
        ax.axhline(v, color=col, lw=1.1, ls="--", alpha=0.9)
        ax.text(n + 0.6, v, f" {lab} {round_lvl(v, st):,.0f}", color=col, va="center", fontsize=8.5, fontweight="bold")
    ax.annotate("", xy=(n + 0.2, a["r2"]), xytext=(n + 0.2, a["r1"]),
                arrowprops=dict(arrowstyle="->", color="#76ff03", lw=2))
    ax.annotate("", xy=(n + 0.2, a["s2"]), xytext=(n + 0.2, a["s1"]),
                arrowprops=dict(arrowstyle="->", color="#ff1744", lw=2))
    ax.set_xlim(-1, n + 7)
    lo = min(min(x["l"] for x in d[-12:]), a["s2"])          # zoom on the last days + the levels
    hi = max(max(x["h"] for x in d[-12:]), a["r2"])
    pad = (hi - lo) * 0.04
    ax.set_ylim(lo - pad, hi + pad)
    ax.legend(loc="upper left", fontsize=8, facecolor="#131722", edgecolor="#2a2f3a", labelcolor="#c9ced8")
    ax.set_title(title, color="#ffffff", fontsize=12, fontweight="bold", loc="left")
    rs = [None] * len(days)
    for j in range(15, len(days) + 1):
        rs[j - 1] = rsi(c[:j])
    rs = rs[-30:]
    axr.plot(xs, [x if x is not None else math.nan for x in rs], color="#b388ff", lw=1)
    for lv, col in ((70, "#ef5350"), (30, "#26a69a"), (50, "#555")):
        axr.axhline(lv, color=col, lw=0.7, ls="--")
    axr.set_ylim(10, 90)
    axr.set_ylabel("RSI 14", color="#c9ced8", fontsize=8)
    step = max(1, n // 7)
    axr.set_xticks(list(range(0, n, step)))
    axr.set_xticklabels([d[i]["t"].strftime("%d-%b") for i in range(0, n, step)])
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


def caption(name, a, news_score, news_label, global_pct, when):
    s, label, plan = verdict(a["score"], news_score, global_pct)
    st = a["step"]
    f = lambda x: f"{round_lvl(x, st):,.0f}"
    lines = [f"🌅 <b>{name} PRE-MARKET</b>   {when:%d-%b %H:%M} IST",
             f"Outlook: <b>{label}</b> (score {s:+d})",
             f"Plan: {plan}",
             "",
             f"<b>Daily chart</b>: close {a['close']:,.1f} ({a['chg']:+.2f}%), RSI {a['rsi']:.0f}" if a["rsi"] is not None
             else f"<b>Daily chart</b>: close {a['close']:,.1f} ({a['chg']:+.2f}%)"]
    lines += ["• " + w for w in a["why"]]
    lines += ["", f"<b>Levels</b>: R2 {f(a['r2'])} · R1 {f(a['r1'])} · Pivot {f(a['pivot'])} · S1 {f(a['s1'])} · S2 {f(a['s2'])}"]
    lines += scenarios(a)
    lines += ["", f"News mood: <b>{news_label}</b> ({news_score:+d})" +
              ("" if global_pct is None else f" · Global cues avg {global_pct:+.2f}%")]
    lines.append("<i>Rough read of public data, not a forecast or advice. Trade only on a BUY alert with a stop-loss.</i>")
    return "\n".join(lines)
