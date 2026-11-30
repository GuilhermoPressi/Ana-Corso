#!/usr/bin/env python3
"""Renderizador de cortes verticais a partir de config/<ID>.json + config/_estilo.json.

Uso:
  python3 scripts/render.py config/YT01-C01.json --previa     # folha de quadros-chave em review/
  python3 scripts/render.py config/YT01-C01.json              # render final em export/ + leve em export_leve/

Pipeline (cache em trabalho/cache/<ID>/, refeito só quando a parte da config muda):
  1. EDL: segmentos -> pedaços sem silêncios longos (limites de palavra do whisper)
  2. Áudio: pedaços com crossfade de 20 ms -> loudnorm 2 passagens (-14 LUFS, -1 dBTP)
  3. Legenda/gancho: .ass (Anton) no tempo de saída
  4. Vídeo: decodifica o original 4K, apaga o PiP, borra áreas sensíveis, recorta a ROI com
     câmera suave (ease in-out), compõe a webcam quadrada e o @, e envia para o x264.
"""
import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "trabalho"
FONTS = ROOT / "assets" / "fonts"
SRC_W, SRC_H = 3840, 2160
VID = WORK  # pasta de trabalho do vídeo atual (trabalho/<YTxx>), definida em load_cfg


# ---------------------------------------------------------------- config
def deep_merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_cfg(path):
    cfg = json.loads(Path(path).read_text())
    est = json.loads((ROOT / "config" / "_estilo.json").read_text())
    est_v = ROOT / "config" / f"_estilo_{Path(cfg['fonte']).stem}.json"
    if est_v.exists():
        est = deep_merge(est, json.loads(est_v.read_text()))
    if cfg.get("formato") == "horizontal":
        est = deep_merge(est, est.get("horizontal", {}))
    cfg["E"] = deep_merge(est, cfg.get("estilo", {}))
    global VID
    VID = WORK / Path(cfg["fonte"]).stem
    return cfg


def h(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]


# ---------------------------------------------------------------- palavras
def load_words():
    d = json.loads((VID / "transcricao_revisada.json").read_text())
    raw = [w for s in d["segments"] for w in s["words"]]
    # junta tokens que o whisper separa: "R" "$" -> "R$", "50" "%" -> "50%", "2" ".39" -> "2.39"
    words = []
    for w in raw:
        t = w["w"].strip()
        if not t:
            continue
        if words and re.match(r"^[%$,.]", t) and not t.startswith("..."):
            words[-1] = {**words[-1], "w": words[-1]["w"] + t, "e": w["e"]}
        else:
            words.append(dict(w, w=t))
    return words


# ---------------------------------------------------------------- 1. EDL
_ENERGIA = None


def energia():
    """Envelope de energia (dBFS a cada 10 ms) do áudio original, gerado na Etapa 1."""
    global _ENERGIA
    if _ENERGIA is None:
        _ENERGIA = np.load(VID / "energia_10ms.npy")
    return _ENERGIA


def silencio_thr(E):
    db = energia()
    return float(np.percentile(db, 10)) + E["ritmo"].get("silencio_acima_do_piso_db", 8)


def silencios(t0, t1, E):
    """Trechos de silêncio real (energia < limiar por >= silencio_min) entre t0 e t1: [(ini, fim), ...]."""
    db, thr = energia(), silencio_thr(E)
    need = int(E["ritmo"].get("silencio_min", 0.06) * 100)
    i0, i1 = max(0, int(t0 * 100)), min(len(db), int(t1 * 100))
    runs, st = [], None
    for i in range(i0, i1):
        if db[i] < thr:
            st = i if st is None else st
        else:
            if st is not None and i - st >= need:
                runs.append((st / 100, i / 100))
            st = None
    if st is not None and i1 - st >= need:
        runs.append((st / 100, i1 / 100))
    return runs


def fronteira(a, b, E, alcance=1.2):
    """Entre a palavra a e a palavra b (b pode ser None = fim do material).
    Retorna (fim_de_a, inicio_de_b, pausa_real, emendado). Procura numa janela que cobre o erro do whisper (~0,2 s)."""
    R = E["ritmo"]
    t0 = a["e"] - 0.15
    t1 = (b["s"] + 0.15) if b else a["e"] + alcance
    runs = silencios(t0, t1, E)
    if b is None:
        if runs:
            rs, re_ = runs[0]
            return rs + R["pad_depois"], None, re_ - rs, False
        return t1, None, 0.0, True
    if runs:
        rs, re_ = max(runs, key=lambda r: r[1] - r[0])
        meio = (rs + re_) / 2
        return min(rs + R["pad_depois"], meio), max(re_ - R["pad_antes"], meio), re_ - rs, False
    # sem silêncio: fala emendada -> corta no ponto de menor energia
    db = energia()
    i0, i1 = int(t0 * 100), int(t1 * 100)
    m = (i0 + int(np.argmin(db[i0:i1]))) / 100
    return m, m, 0.0, True


def build_edl(cfg, words):
    E = cfg["E"]
    fps = E["saida"]["fps"]
    R = E["ritmo"]
    pieces = []
    avisos = []
    for si, seg in enumerate(cfg["segmentos"]):
        # "de" = início da 1ª palavra; "ate" = início da última palavra (ela entra inteira)
        ws = [w for w in words if seg["de"] - 0.02 <= w["s"] <= seg["ate"] + 0.02]
        if not ws:
            sys.exit(f"segmento {si} sem palavras")
        idx0, idx1 = words.index(ws[0]), words.index(ws[-1])
        prv = words[idx0 - 1] if idx0 > 0 else None
        nxt = words[idx1 + 1] if idx1 + 1 < len(words) else None
        # início do segmento
        if prv:
            _, ga, _, em = fronteira(prv, ws[0], E)
            if em:
                avisos.append(f"seg {si}: início emendado com a palavra anterior ({prv['w']}|{ws[0]['w']})")
        else:
            ga = ws[0]["s"] - R["pad_antes"]
        cur_a = ga
        for k in range(len(ws) - 1):
            fa, ib, pausa, _ = fronteira(ws[k], ws[k + 1], E)
            if pausa > R["gap_max"]:
                pieces.append({"a": round(cur_a, 4), "n": max(1, round((fa - cur_a) * fps)), "seg": si})
                cur_a = ib
        # fim do segmento
        if nxt and nxt["s"] - ws[-1]["e"] < 1.5:
            gb, _, _, em = fronteira(ws[-1], nxt, E)
            if em:
                avisos.append(f"seg {si}: fim emendado com a palavra seguinte ({ws[-1]['w']}|{nxt['w']})")
        else:
            gb, _, _, _ = fronteira(ws[-1], None, E)
        if si == len(cfg["segmentos"]) - 1:
            lim = (nxt["s"] - 0.05) if nxt else gb + 1
            gb = min(max(gb, ws[-1]["e"] + R["cauda_final"]), max(gb, lim)) if not (nxt and nxt["s"] - ws[-1]["e"] < 0.3) else gb
        pieces.append({"a": round(cur_a, 4), "n": max(1, round((gb - cur_a) * fps)), "seg": si})
    t = 0
    for p in pieces:
        p["out"] = t
        t += p["n"] / fps
    build_edl.avisos = avisos
    return pieces, t


def src_to_out(pieces, fps, ts):
    for p in pieces:
        if p["a"] - 1e-3 <= ts < p["a"] + p["n"] / fps:
            return p["out"] + ts - p["a"]
    return None


# ---------------------------------------------------------------- 2. áudio
def build_audio(cfg, pieces, cache, teto_extra=0.0):
    E = cfg["E"]
    A = E["audio"]
    fps = E["saida"]["fps"]
    key = h([pieces, A, round(teto_extra, 2)])
    out = cache / f"audio_{key}.wav"
    if out.exists():
        return out
    sr = A["taxa"]
    xf = int(sr * A["crossfade_ms"] / 1000)
    chunks = []
    for p in pieces:
        dur = p["n"] / fps + xf / sr
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{p['a']:.4f}", "-i", str(ROOT / cfg["fonte"]),
                              "-t", f"{dur:.4f}", "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
        x = np.frombuffer(raw, np.float32).copy()
        need = int(round(p["n"] / fps * sr)) + xf
        x = np.pad(x, (0, max(0, need - len(x))))[:need]
        chunks.append(x)
    # overlap-add com crossfade equal-power de xf amostras
    fade_in = np.sin(np.linspace(0, np.pi / 2, xf)) ** 2
    fade_out = 1 - fade_in
    total = sum(len(c) - xf for c in chunks) + xf
    y = np.zeros(total, np.float32)
    pos = 0
    for i, c in enumerate(chunks):
        c = c.copy()
        if i > 0:
            c[:xf] *= fade_in
        if i < len(chunks) - 1:
            c[-xf:] *= fade_out
        y[pos:pos + len(c)] += c
        pos += len(c) - xf
    fi, fo = int(sr * 0.015), int(sr * 0.06)
    y[:fi] *= np.linspace(0, 1, fi)
    y[-fo:] *= np.linspace(1, 0, fo)
    pre = cache / f"audio_{key}_pre.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "-", str(pre)],
                   input=y.tobytes(), check=True)
    # loudness: ganho exato + limitador de pico (true peak), medido e corrigido em 2 passagens
    def medir(f):
        lg = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(f), "-af", "ebur128=peak=true",
                             "-f", "null", "-"], capture_output=True, text=True).stderr
        return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", lg)[-1]), float(re.findall(r"Peak:\s+(-?[\d.]+) dBFS", lg)[-1])
    alvo, tp = A["lufs"], A["true_peak"]
    lim = 10 ** ((tp - 0.5 - teto_extra) / 20)
    ganho = alvo - medir(pre)[0]
    for _ in range(3):
        af = (f"volume={ganho:.2f}dB,aresample=192000,alimiter=limit={lim:.4f}:attack=3:release=60:level=disabled,"
              f"aresample={sr}")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(pre), "-af", af, "-ac", "2", "-c:a", "pcm_f32le",
                        str(out)], check=True)
        i_med, p_med = medir(out)
        if abs(i_med - alvo) <= 0.2:
            break
        ganho += alvo - i_med
    return out


# ---------------------------------------------------------------- 3. legenda / gancho (.ass)
def ass_color(hexrgb):
    r, g, b = hexrgb[0:2], hexrgb[2:4], hexrgb[4:6]
    return f"&H00{b}{g}{r}".upper()


def ass_time(t):
    t = max(0, t)
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def norm(w):
    return re.sub(r"[^\wÀ-ÿ%$]", "", w.lower())


def build_ass(cfg, pieces, words, total, cache):
    E = cfg["E"]
    G, L = E["gancho"], E["legenda"]
    fps = E["saida"]["fps"]
    W, H = E["saida"]["largura"], E["saida"]["altura"]
    key = h([pieces, G, L, cfg.get("gancho_texto"), cfg.get("destaques"), cfg.get("legenda_pos")])
    out = cache / f"legenda_{key}.ass"
    if out.exists():
        return out
    dest = {norm(x) for x in cfg.get("destaques", [])}
    hi = ass_color(L["destaque"])
    # palavras no tempo de saída (respeitando a ordem dos pedaços, inclusive gancho reordenado)
    ow = []
    for p in pieces:
        a, b = p["a"], p["a"] + p["n"] / fps
        for w in words:
            if a - 0.01 <= w["s"] < b - 0.03:
                ow.append({"w": w["w"], "s": p["out"] + w["s"] - a, "e": min(p["out"] + w["e"] - a, p["out"] + p["n"] / fps),
                           "seg": p["seg"]})
    blocks = []
    for w in ow:
        cur = blocks[-1] if blocks else None
        txt = " ".join(x["w"] for x in cur) if cur else ""
        if (cur is None or cur[-1]["seg"] != w["seg"] or len(cur) >= L["max_palavras"] or re.search(r"[.,?!;:]$", cur[-1]["w"])
                or w["s"] - cur[-1]["e"] > L["pausa_quebra"] or len(txt) + 1 + len(w["w"]) > L["max_chars"]):
            blocks.append([w])
        else:
            cur.append(w)
    pos_y = cfg.get("legenda_pos", {}).get("base_y", L["base_y"])
    lines = []
    for i, b in enumerate(blocks):
        s = b[0]["s"]
        e = blocks[i + 1][0]["s"] if i + 1 < len(blocks) and blocks[i + 1][0]["s"] - b[-1]["e"] < 0.6 else b[-1]["e"] + 0.2
        e = min(e, total)
        parts = []
        for w in b:
            t = re.sub(r"[.,;:]+$", "", w["w"]).upper()
            if norm(w["w"]) in dest or re.search(r"\d", w["w"]):
                t = f"{{\\c{hi}}}{t}{{\\r}}"
            parts.append(t)
        anim = r"{\fscx88\fscy88\t(0,70,\fscx104\fscy104)\t(70,120,\fscx100\fscy100)}"
        lines.append(f"Dialogue: 1,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,{{\\pos({W // 2},{pos_y})}}{anim}{' '.join(parts)}")
    # gancho: [palavras] em destaque; quebra em 2 linhas se longo
    g = "" if cfg.get("headline") else cfg.get("gancho_texto", "")
    if g:
        gtxt = re.sub(r"\[([^\]]+)\]", lambda m: f"{{\\c{ass_color(G['destaque'])}}}{m.group(1)}{{\\r}}", g)
        plain = re.sub(r"\[|\]", "", g)
        if len(plain) > 16 and "\\N" not in gtxt:
            ws = gtxt.split(" ")
            # quebra no ponto mais equilibrado
            pl = lambda xs: len(re.sub(r"\{[^}]*\}", "", " ".join(xs)))
            best = min(range(1, len(ws)), key=lambda k: abs(pl(ws[:k]) - pl(ws[k:])))
            gtxt = " ".join(ws[:best]) + "\\N" + " ".join(ws[best:])
        anim = r"{\fad(0,180)\fscx55\fscy55\t(0,110,\fscx106\fscy106)\t(110,190,\fscx100\fscy100)}"
        lines.append(f"Dialogue: 2,{ass_time(0)},{ass_time(G['dur'])},Hook,,0,0,0,,{{\\pos({W // 2},{G['margem_topo']})}}{anim}{gtxt}")
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,{G['fonte']},{G['tamanho']},{ass_color(G['cor'])},&H000000FF,&H00000000,&H96000000,0,0,0,0,100,100,1,0,1,{G['contorno']},{G['sombra']},8,40,40,0,1
Style: Cap,{L['fonte']},{L['tamanho']},{ass_color(L['cor'])},&H000000FF,&H00000000,&H96000000,0,0,0,0,100,100,1,0,1,{L['contorno']},{L['sombra']},2,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    out.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------- 4. vídeo
def ease(x):
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x) if x < 1 else 1.0


def roi_params(roi, E):
    x, y, w, hh = roi
    J = E["janela_conteudo"]
    win_h = J["y1"] - J["y0"]
    s = max(w / E["saida"]["largura"], hh / win_h)
    s = max(s, E["zoom"]["s_min"])
    s = min(s, SRC_H / E["saida"]["altura"] * 1.6)
    return (x + w / 2, y + hh / 2, s)


def camera_at(keys, t, E):
    """keys: lista ordenada por t. Retorna (cx, cy, s) com transição ease in-out."""
    ks = [k for k in keys if k["t"] <= t + 1e-6]
    if not ks:
        return roi_params(keys[0]["roi"], E)
    k = ks[-1]
    i = keys.index(k)
    cur = roi_params(k["roi"], E)
    if i == 0 or k.get("ease", 0) <= 0:
        return cur
    prev = camera_at(keys[:i], k["t"] - 1e-4, E)
    u = ease((t - k["t"]) / k["ease"])
    cx = prev[0] + (cur[0] - prev[0]) * u
    cy = prev[1] + (cur[1] - prev[1]) * u
    s = math.exp(math.log(prev[2]) + (math.log(cur[2]) - math.log(prev[2])) * u)
    return (cx, cy, s)


class Compositor:
    def __init__(self, cfg):
        self.cfg = cfg
        E = self.E = cfg["E"]
        self.W, self.H = E["saida"]["largura"], E["saida"]["altura"]
        J = E["janela_conteudo"]
        self.cy_out = (J["y0"] + J["y1"]) / 2
        wc = E["webcam"]
        bx, by, bw, bh = wc["fonte_caixa"]
        side = wc["lado_fonte"]
        cxw = wc.get("centro_x_fonte")
        if cxw is None and not (VID / "webcam.json").exists():
            cxw = bx + bw / 2
        if cxw is None:
            wj = json.loads((VID / "webcam.json").read_text())
            cxw = float(np.median([s["rosto"][0] + s["rosto"][2] / 2 for s in wj["amostras"] if s.get("rosto")]))
        x0 = int(round(min(max(cxw - side / 2, bx), bx + bw - side)))
        self.cam_src = (x0, by + (bh - side) // 2, side)
        S = wc["lado_saida"]
        self.cam_S = S
        self.cam_x = self.W - wc["margem_direita"] - S if wc.get("canto", "direita") == "direita" else wc["margem_direita"]
        self.cam_y = wc["base_y"] - S
        # máscaras do quadrado arredondado, borda e sombra (pré-calculadas)
        m = np.zeros((S, S), np.uint8)
        r = wc["raio"]
        cv2.rectangle(m, (r, 0), (S - r - 1, S - 1), 255, -1)
        cv2.rectangle(m, (0, r), (S - 1, S - r - 1), 255, -1)
        for cx_, cy_ in [(r, r), (S - r - 1, r), (r, S - r - 1), (S - r - 1, S - r - 1)]:
            cv2.circle(m, (cx_, cy_), r, 255, -1, cv2.LINE_AA)
        self.cam_mask = cv2.GaussianBlur(m, (3, 3), 0).astype(np.float32)[..., None] / 255
        bpx = wc["borda_px"]
        inner = cv2.erode(m, np.ones((2 * bpx + 1, 2 * bpx + 1), np.uint8))
        self.cam_border = ((m.astype(np.float32) - inner) / 255 * wc["borda_alpha"])[..., None]
        pad = wc["sombra_blur"] * 2
        sh = np.zeros((S + 2 * pad, S + 2 * pad), np.float32)
        sh[pad + wc["sombra_offset"]:pad + wc["sombra_offset"] + S, pad:pad + S] = m / 255
        sh = cv2.GaussianBlur(sh, (0, 0), wc["sombra_blur"] / 2) * wc["sombra_alpha"]
        self.sh, self.sh_pad = sh[..., None], pad
        self.overlay = self._arroba() if self.E["arroba"].get("ativo", True) else None
        self.horizontal = self.W > self.H
        self.headline = self._headline() if cfg.get("headline") else None
        # vídeos em que a webcam alterna tela cheia / quadradinho (trabalho/<YT>/rosto.json)
        self.rosto = None
        if E.get("layout_rosto") and (VID / "rosto.json").exists():
            am = json.loads((VID / "rosto.json").read_text())["amostras"]
            est = [a["estado"] for a in am]
            for i in range(len(est)):  # 'sem_rosto' herda o estado vizinho mais próximo
                if est[i] == "sem_rosto":
                    j = next((k for d in range(1, 30) for k in (i - d, i + d) if 0 <= k < len(est) and est[k] != "sem_rosto"), None)
                    est[i] = est[j] if j is not None else "cheia"
            cx = np.array([a["rosto"][0] + a["rosto"][2] / 2 if a.get("rosto") and a["estado"] == "cheia" else np.nan for a in am])
            cy = np.array([a["rosto"][1] + a["rosto"][3] / 2 if a.get("rosto") and a["estado"] == "cheia" else np.nan for a in am])
            fh = np.array([a["rosto"][3] if a.get("rosto") and a["estado"] == "cheia" else np.nan for a in am])
            def suav(v, k=7):
                v = v.copy()
                ok = ~np.isnan(v)
                v[~ok] = np.interp(np.flatnonzero(~ok), np.flatnonzero(ok), v[ok]) if ok.any() else 1920
                return np.array([np.median(v[max(0, i - k):i + k + 1]) for i in range(len(v))])
            self.rosto = {"estado": est, "cx": suav(cx), "cy": suav(cy), "fh": suav(fh)}
            self.graficos = json.loads((VID / "rosto.json").read_text()).get("graficos", [])

    def estado(self, t):
        if self.rosto is None:
            return "pip"
        if any(a <= t < b for a, b in self.graficos):
            return "grafico"
        i = int(min(max(t, 0), len(self.rosto["estado"]) - 1))
        return self.rosto["estado"][i]

    def rosto_em(self, t):
        r = self.rosto
        x = min(max(t, 0), len(r["cx"]) - 1)
        i, fr = int(x), x - int(x)
        j = min(i + 1, len(r["cx"]) - 1)
        return tuple(r[k][i] * (1 - fr) + r[k][j] * fr for k in ("cx", "cy", "fh"))

    def pip_caixa(self, t):
        for c in self.E.get("pip_caixas", []):
            if c["de"] <= t < c["ate"]:
                return c["caixa"]
        return None

    def _headline(self):
        """Faixa vermelha com texto branco (padrão dos reels do @guilhermopressi)."""
        Hs = self.E["headline"]
        txt = self.cfg["headline"]
        f = ImageFont.truetype(str(FONTS / Hs["fonte"]), Hs["tamanho"])
        d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        maxw = Hs["largura"] - 2 * Hs["pad_x"]
        lines = []
        for par in txt.split("\n"):
            cur = ""
            for w in par.split():
                t = (cur + " " + w).strip()
                if d.textlength(t, font=f) <= maxw or not cur:
                    cur = t
                else:
                    lines.append(cur)
                    cur = w
            lines.append(cur)
        asc, desc = f.getmetrics()
        lh = int((asc + desc) * Hs["entrelinha"])
        bw = Hs["largura"] if Hs.get("largura_fixa", True) else int(max(d.textlength(l, font=f) for l in lines) + 2 * Hs["pad_x"])
        bh = lh * len(lines) + 2 * Hs["pad_y"] - int((asc + desc) * (Hs["entrelinha"] - 1))
        img = Image.new("RGBA", (bw, bh), tuple(int(Hs["cor_caixa"][i:i + 2], 16) for i in (1, 3, 5)) + (int(255 * Hs["alpha_caixa"]),))
        dr = ImageDraw.Draw(img)
        for k, l in enumerate(lines):
            tw = dr.textlength(l, font=f)
            dr.text(((bw - tw) / 2, Hs["pad_y"] + k * lh), l, font=f, fill=(255, 255, 255, 255))
        arr = np.array(img).astype(np.float32)
        x0 = (self.W - bw) // 2
        y0 = Hs["y_topo"]
        self.headline_box = (x0, y0, bw, bh, len(lines))
        return (x0, y0, arr[..., 2::-1].copy(), arr[..., 3:] / 255)

    def _sobrepor(self, out, ov):
        ox, oy, rgb, al = ov
        if ov is self.headline:
            dur = self.E["headline"].get("dur")
            t = getattr(self, "t_out", 0.0)
            if dur is not None:
                fade = self.E["headline"].get("fade", 0.25)
                if t >= dur:
                    return out
                if t > dur - fade:
                    al = al * ((dur - t) / fade)
        hh, ww = rgb.shape[:2]
        reg = out[oy:oy + hh, ox:ox + ww].astype(np.float32)
        out[oy:oy + hh, ox:ox + ww] = (reg * (1 - al) + rgb * al).astype(np.uint8)
        return out

    def _arroba(self):
        a = self.E["arroba"]
        img = Image.new("RGBA", (self.W, self.H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        f = ImageFont.truetype(str(FONTS / "Anton-Regular.ttf"), a["tam_texto"])
        tw = d.textlength(a["texto"], font=f)
        T = a["tam_icone"]
        gap = 12
        x0 = a["x"]
        y0 = a["y"]
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ds = ImageDraw.Draw(sh)
        if a.get("pilula_alpha", 0) > 0:
            ds.rounded_rectangle([x0 - 14, y0 - 10, x0 + T + gap + tw + 16, y0 + T + 10], radius=(T + 20) // 2,
                                 fill=(0, 0, 0, int(255 * a["pilula_alpha"])))
        lw = max(3, T // 11)
        for dd, col, off in [(ds, (0, 0, 0, 170), 2), (d, (255, 255, 255, 255), 0)]:
            ix, iy = x0 + off, y0 + off
            dd.rounded_rectangle([ix, iy, ix + T, iy + T], radius=T // 4, outline=col, width=lw)
            c, rr, dot = T / 2, T * 0.22, T * 0.07
            dd.ellipse([ix + c - rr, iy + c - rr, ix + c + rr, iy + c + rr], outline=col, width=lw)
            dd.ellipse([ix + T * 0.76 - dot, iy + T * 0.24 - dot, ix + T * 0.76 + dot, iy + T * 0.24 + dot], fill=col)
            bb = d.textbbox((0, 0), a["texto"], font=f)
            ty = iy + (T - (bb[3] - bb[1])) / 2 - bb[1]
            dd.text((ix + T + gap, ty), a["texto"], font=f, fill=col)
        from PIL import ImageFilter
        img = Image.alpha_composite(sh.filter(ImageFilter.GaussianBlur(1.5)), img)
        arr = np.array(img).astype(np.float32)
        arr[..., 3] *= a["alpha"]
        ys, xs = np.nonzero(arr[..., 3] > 0)
        y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
        rgba = arr[y0:y1, x0:x1]
        return (x0, y0, rgba[..., 2::-1].copy(), (rgba[..., 3:] / 255))

    def _borrar(self, frame, t_src, x0=0, y0=0, x1=SRC_W, y1=SRC_H):
        boxes = [b for b in self.E["borrar_padrao"] + self.cfg.get("borrar", [])
                 if (b.get("de") is None or b["de"] <= t_src <= b.get("ate", 1e9))
                 and b["x"] < x1 and b["x"] + b["w"] > x0 and b["y"] < y1 and b["y"] + b["h"] > y0]
        if not boxes:
            return frame
        f = frame.copy()
        for b in boxes:
            x, y, w, hh = b["x"], b["y"], b["w"], b["h"]
            reg = f[y:y + hh, x:x + w]
            small = cv2.resize(reg, (max(1, w // 24), max(1, hh // 24)), interpolation=cv2.INTER_AREA)
            f[y:y + hh, x:x + w] = cv2.GaussianBlur(cv2.resize(small, (w, hh), interpolation=cv2.INTER_LINEAR), (0, 0), 6)
        return f

    def compose(self, frame, cam_params, t_src, cam_frame=None, t_live=None):
        """frame = tela (pode ser congelada/inserção); cam_frame = quadro ao vivo (webcam); t_live = tempo do quadro ao vivo."""
        cam_frame = frame if cam_frame is None else cam_frame
        t_live = t_src if t_live is None else t_live
        E = self.E
        W, H = self.W, self.H
        if self.horizontal:  # quadro inteiro 16:9, sem quadrado (o PiP original fica)
            out = cv2.resize(self._borrar(frame, t_src), (W, H), interpolation=cv2.INTER_AREA)
            return self._sobrepor(out, self.headline) if self.headline else out
        if self.rosto is not None and self.estado(t_live) == "grafico" and abs(t_src - t_live) < 1e-3:
            g = cv2.resize(self._borrar(frame, t_src), (W, W * SRC_H // SRC_W), interpolation=cv2.INTER_AREA)
            bg = cv2.resize(frame, (SRC_W // 16, SRC_H // 16), interpolation=cv2.INTER_AREA)
            bg = cv2.GaussianBlur(cv2.resize(bg[:, (bg.shape[1] - bg.shape[0] * W // H) // 2:][:, :bg.shape[0] * W // H], (W, H)), (0, 0), 25)
            out = (bg * 0.55).astype(np.uint8)
            gy = E.get("grafico_y", 420)
            out[gy:gy + g.shape[0]] = g
            return self._sobrepor(out, self.headline) if self.headline else out
        modo_rosto = self.rosto is not None and self.estado(t_live) == "cheia" and abs(t_src - t_live) < 1e-3
        if modo_rosto:  # você em tela cheia: recorte vertical acompanhando o rosto, sem quadrado
            fx, fy, fh = self.rosto_em(t_live)
            R = E["rosto_vertical"]
            s = R["s"]
            y0 = min(max(R["y_topo_fonte"], 0), SRC_H - H * s)
            cam_params = (min(max(fx, W / 2 * s), SRC_W - W / 2 * s), y0 + self.cy_out * s, s)
        cx, cy, s = cam_params
        x_src0, y_src0 = cx - W / 2 * s, cy - self.cy_out * s
        x_src1, y_src1 = x_src0 + W * s, y_src0 + H * s
        f = self._borrar(frame, t_src, x_src0, y_src0, x_src1, y_src1)
        if not modo_rosto:
            cx_ = self.pip_caixa(t_src) if self.rosto is not None else None
            if cx_ is not None and self.estado(t_src) == "pip":
                pm = {"x0": cx_[0] - 4, "y0": cx_[1] - 4, "y1": cx_[1] + cx_[3] + 4}
            elif self.rosto is not None:
                pm = None
            else:
                pm = E["pip_mascara"]
            if pm and x_src1 > pm["x0"] and y_src0 < pm["y1"] and y_src1 > pm["y0"]:
                f = f.copy() if f is frame else f
                f[pm["y0"]:pm["y1"], pm["x0"]:] = f[pm["y0"]:pm["y1"], pm["x0"] - 3:pm["x0"] - 2]
        # recorte da ROI com subpixel (câmera suave): mapeia fonte -> saída
        M = np.array([[1 / s, 0, -x_src0 / s], [0, 1 / s, -y_src0 / s]], np.float32)
        # recorta só a região necessária (+margem) antes do warp, para economizar
        mx0, my0 = int(max(0, math.floor(x_src0) - 8)), int(max(0, math.floor(y_src0) - 8))
        mx1, my1 = int(min(SRC_W, math.ceil(x_src1) + 8)), int(min(SRC_H, math.ceil(y_src1) + 8))
        sub = f[my0:my1, mx0:mx1]
        M[0, 2] += mx0 / s
        M[1, 2] += my0 / s
        out = cv2.warpAffine(sub, M, (W, H), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_CONSTANT,
                             borderValue=tuple(int(v) for v in E.get("fundo_cor", [22, 18, 16])))
        if s < E["zoom"]["nitidez_abaixo_de"]:
            bl = cv2.GaussianBlur(out, (0, 0), 1.2)
            out = cv2.addWeighted(out, 1.35, bl, -0.35, 0)
        # áreas fora da tela (ROI perto da borda): fundo escuro com degradê suave
        top = int(math.ceil((0 - y_src0) / s))
        bot = int(math.floor((SRC_H - y_src0) / s))
        dark = np.array(E.get("fundo_cor", [22, 18, 16]), np.float32)  # BGR
        fe = 48
        if bot < H:
            b0 = max(0, bot)
            out[b0:] = dark.astype(np.uint8)
            a0 = max(0, b0 - fe)
            if b0 > a0:
                k = np.linspace(0, 1, b0 - a0, dtype=np.float32)[:, None, None]
                out[a0:b0] = (out[a0:b0].astype(np.float32) * (1 - k) + dark * k).astype(np.uint8)
        if top > 0:
            t1 = min(H, top)
            out[:t1] = dark.astype(np.uint8)
            b1 = min(H, t1 + fe)
            k = np.linspace(1, 0, b1 - t1, dtype=np.float32)[:, None, None]
            out[t1:b1] = (out[t1:b1].astype(np.float32) * (1 - k) + dark * k).astype(np.uint8)
        if modo_rosto:
            return self._sobrepor(out, self.headline) if self.headline else out
        # webcam quadrada com sombra, cantos arredondados e borda
        x0, y0, side = self.cam_src
        if self.rosto is not None:
            if self.estado(t_live) == "pip" and self.pip_caixa(t_live):
                bx, by, bw, bh = self.pip_caixa(t_live)
                side = bh
                y0 = by
                x0 = int(min(max(bx + bw / 2 - side / 2, bx), bx + bw - side))
            else:  # webcam em tela cheia no original: quadrado recortado em volta do rosto
                fx, fy, fh = self.rosto_em(t_live)
                side = int(min(SRC_H, fh * self.E["rosto_vertical"].get("quadrado_x_rosto", 2.4)))
                x0 = int(min(max(fx - side / 2, 0), SRC_W - side))
                y0 = int(min(max(fy - side * 0.42, 0), SRC_H - side))
        cam = cv2.resize(cam_frame[y0:y0 + side, x0:x0 + side], (self.cam_S, self.cam_S), interpolation=cv2.INTER_AREA)
        cxo, cyo, S, p = self.cam_x, self.cam_y, self.cam_S, self.sh_pad
        ya, yb, xa, xb = cyo - p, cyo + S + p, cxo - p, cxo + S + p
        sh = self.sh[max(0, -ya):self.sh.shape[0] - max(0, yb - H), max(0, -xa):self.sh.shape[1] - max(0, xb - W)]
        reg = out[max(0, ya):min(H, yb), max(0, xa):min(W, xb)].astype(np.float32)
        out[max(0, ya):min(H, yb), max(0, xa):min(W, xb)] = (reg * (1 - sh)).astype(np.uint8)
        reg = out[cyo:cyo + S, cxo:cxo + S].astype(np.float32)
        comp = reg * (1 - self.cam_mask) + cam.astype(np.float32) * self.cam_mask
        comp = comp * (1 - self.cam_border) + 255 * self.cam_border
        out[cyo:cyo + S, cxo:cxo + S] = comp.astype(np.uint8)
        if self.headline:
            out = self._sobrepor(out, self.headline)
        # @ e ícone (opcional)
        if self.overlay is None:
            return out
        ox, oy, rgb, al = self.overlay
        reg = out[oy:oy + rgb.shape[0], ox:ox + rgb.shape[1]].astype(np.float32)
        out[oy:oy + rgb.shape[0], ox:ox + rgb.shape[1]] = (reg * (1 - al) + rgb * al).astype(np.uint8)
        return out


def insercao(cfg, ts):
    """Inserção de contexto: a TELA vem de outro momento do vídeo (tela_t), enquanto áudio e webcam seguem em ts."""
    for ins in cfg.get("insercoes", []):
        if ins["de"] <= ts < ins["ate"]:
            return ins
    return None


def tela_t_de(ins, ts):
    return ins["tela_t"] + ((ts - ins["de"]) if ins.get("modo", "video") == "video" else 0.0)


def congelado(cfg, ts):
    for c in cfg.get("congelar", []):
        if c["de"] <= ts < c["ate"]:
            return c["quadro"]
    return None


def seg_keys(cfg, si):
    seg = cfg["segmentos"][si]
    keys = seg.get("camera") or cfg["camera"]
    return sorted(keys, key=lambda k: k["t"])


def decode_range(src, a, nframes, fps):
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{a:.4f}", "-i", src, "-frames:v", str(nframes),
           "-vf", f"fps={fps},scale=in_color_matrix=bt709:out_color_matrix=bt709,format=bgr24",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-threads", "4", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=SRC_W * SRC_H * 3)
    size = SRC_W * SRC_H * 3
    try:
        for _ in range(nframes):
            buf = p.stdout.read(size)
            if len(buf) < size:
                break
            yield np.frombuffer(buf, np.uint8).reshape(SRC_H, SRC_W, 3)
    finally:
        p.kill()
        p.stdout.close()
        p.wait()


class InsercaoDecoder:
    """Decodifica as telas das inserções sob demanda, avançando um gerador por inserção (pouca memória)."""
    def __init__(self, src):
        self.src, self.gen, self.pos, self.last = src, {}, {}, {}

    def get(self, key, t, fps):
        k = (key)
        if k not in self.gen or t < self.pos[k] - 1e-6 or t - self.pos[k] > 2.0:
            if k in self.gen:
                self.gen[k].close()
            self.gen[k] = decode_range(self.src, t, 10 ** 6, fps)
            self.pos[k] = t
            self.last[k] = next(self.gen[k]).copy()
        while self.pos[k] + 1 / fps <= t + 1e-6:
            try:
                self.last[k] = next(self.gen[k]).copy()
            except StopIteration:
                break
            self.pos[k] += 1 / fps
        return self.last[k]


def frame_at(src, t):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.4f}", "-i", src, "-frames:v", "1", "-vf",
                          "scale=in_color_matrix=bt709:out_color_matrix=bt709,format=bgr24", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(SRC_H, SRC_W, 3)


def burn_ass_on_image(img_path, ass, t, out_path):
    """Queima a legenda .ass num único quadro, no instante t da saída (para as folhas de revisão)."""
    vf = f"setpts=PTS+{t:.3f}/TB,subtitles='{ass}':fontsdir='{FONTS}'"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(img_path), "-vf", vf, "-frames:v", "1", str(out_path)],
                   check=True)


# ---------------------------------------------------------------- principal
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("config")
    ap.add_argument("--previa", action="store_true", help="gera só a folha de quadros-chave")
    ap.add_argument("--tempos", help="tempos de saída (s) para a prévia, separados por vírgula")
    args = ap.parse_args()
    cfg = load_cfg(args.config)
    E = cfg["E"]
    fps = E["saida"]["fps"]
    src = str(ROOT / cfg["fonte"])
    cache = VID / "cache" / cfg["id"]
    cache.mkdir(parents=True, exist_ok=True)
    words = load_words()
    pieces, total = build_edl(cfg, words)
    (cache / "edl.json").write_text(json.dumps({"pecas": pieces, "duracao": total}, indent=1))
    ass = build_ass(cfg, pieces, words, total, cache)
    comp = Compositor(cfg)
    print(f"{cfg['id']}: {len(pieces)} pedaços, {total:.2f}s de saída")

    if args.previa:
        tempos = [float(x) for x in args.tempos.split(",")] if args.tempos else cfg.get("previa", [1.0, total * 0.35, total * 0.65, total - 0.4])
        rot = cfg.get("previa_rotulos", ["gancho", "zoom", "legenda sobre a tela", "final"])
        tiles = []
        for i, to in enumerate(tempos):
            p = max((p for p in pieces if p["out"] <= to + 1e-6), key=lambda p: p["out"])
            ts = p["a"] + (to - p["out"])
            cq = congelado(cfg, ts)
            ins = insercao(cfg, ts)
            comp.t_out = to
            fr_live = frame_at(src, ts)
            fr = frame_at(src, tela_t_de(ins, ts)) if ins else (frame_at(src, cq) if cq else fr_live)
            cam = camera_at(sorted(ins["camera"], key=lambda k: k["t"]), ts - ins["de"], E) if ins else \
                camera_at(seg_keys(cfg, p["seg"]), ts, E)
            img = comp.compose(fr, cam, tela_t_de(ins, ts) if ins else (cq or ts), cam_frame=fr_live, t_live=ts)
            tmp = cache / f"previa_{i}.png"
            cv2.imwrite(str(tmp), img)
            outp = cache / f"previa_{i}_leg.png"
            burn_ass_on_image(tmp, ass, to, outp)
            im = cv2.imread(str(outp))
            # guias da área segura (só na prévia)
            g = im.copy()
            for yy in (int(comp.H * E["area_segura"]["topo_pct"] / 100), int(comp.H * (1 - E["area_segura"]["base_pct"] / 100))):
                for xx in range(0, comp.W, 40):
                    cv2.line(g, (xx, yy), (xx + 20, yy), (0, 0, 255), 3)
            im = cv2.addWeighted(g, 0.85, im, 0.15, 0)
            lab = f"{rot[i] if i < len(rot) else ''}  {to:.1f}s (orig {ts:.1f}s)"
            cv2.rectangle(im, (0, comp.H - 70), (comp.W, comp.H), (0, 0, 0), -1)
            cv2.putText(im, lab, (20, comp.H - 22), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (255, 255, 255), 3, cv2.LINE_AA)
            tiles.append(cv2.resize(im, (540, 960) if comp.H > comp.W else (960, 540), interpolation=cv2.INTER_AREA))
        sheet = np.hstack(tiles)
        dst = ROOT / "review" / f"{cfg['id']}_quadros.jpg"
        cv2.imwrite(str(dst), sheet, [cv2.IMWRITE_JPEG_QUALITY, 90])
        print("prévia:", dst)
        return

    audio = build_audio(cfg, pieces, cache)
    Enc = E["encode"]
    final = ROOT / "export" / f"{cfg['arquivo']}.mp4"
    vf = (f"subtitles='{ass}':fontsdir='{FONTS}',scale=out_color_matrix=bt709:out_range=tv,format=yuv420p")
    enc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{comp.W}x{comp.H}",
         "-r", str(fps), "-i", "-", "-i", str(audio), "-vf", vf,
         "-c:v", "libx264", "-profile:v", "high", "-preset", Enc["preset"], "-crf", str(Enc["crf"]),
         "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-color_range", "tv", "-c:a", "aac", "-ar", str(E["audio"]["taxa"]), "-b:a", f"{Enc['audio_kbps']}k",
         "-movflags", "+faststart", "-shortest", str(final)], stdin=subprocess.PIPE)
    n_done = 0
    n_total = sum(p["n"] for p in pieces)
    ins_dec = InsercaoDecoder(src)
    # decodifica cada segmento de forma contínua e seleciona os quadros dos pedaços
    for si in range(len(cfg["segmentos"])):
        ps = [p for p in pieces if p["seg"] == si]
        a0 = ps[0]["a"]
        last = ps[-1]
        n_seg = round((last["a"] + last["n"] / fps - a0) * fps) + 2
        keys = seg_keys(cfg, si)
        want = {}
        for p in ps:
            k0 = round((p["a"] - a0) * fps)
            for k in range(p["n"]):
                want[k0 + k] = p["a"] + k / fps
        hold = {}
        for c in cfg.get("congelar", []):
            hold[round((c["quadro"] - a0) * fps)] = None
        for k, fr in enumerate(decode_range(src, a0, n_seg, fps)):
            if k in hold:
                hold[k] = fr.copy()
            if k not in want:
                continue
            ts = want.pop(k)
            cq = congelado(cfg, ts)
            tela = fr
            cam = camera_at(keys, ts, E)
            t_tela = ts
            ins = insercao(cfg, ts)
            if ins is not None:
                t_tela = tela_t_de(ins, ts)
                tela = ins_dec.get(id(ins), t_tela, fps)
                cam = camera_at(sorted(ins["camera"], key=lambda k: k["t"]), ts - ins["de"], E)
            elif cq is not None and hold.get(round((cq - a0) * fps)) is not None:
                tela = hold[round((cq - a0) * fps)]
            comp.t_out = n_done / fps
            img = comp.compose(tela, cam, t_tela if (ins is not None or cq is None) else cq, cam_frame=fr, t_live=ts)
            enc.stdin.write(img.tobytes())
            n_done += 1
            if n_done % 150 == 0:
                print(f"  {n_done}/{n_total} quadros", flush=True)
        # se faltou quadro no fim (arredondamento), repete o último
        for _ in want:
            enc.stdin.write(img.tobytes())
            n_done += 1
    enc.stdin.close()
    enc.wait()
    # true peak medido no AAC final; se estourar, baixa o teto do limitador e remuxa só o áudio
    teto = 0.0
    for _ in range(4):
        lg = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(final), "-vn", "-af", "ebur128=peak=true",
                             "-f", "null", "-"], capture_output=True, text=True).stderr
        tp_fin = float(re.findall(r"Peak:\s+(-?[\d.]+) dBFS", lg)[-1])
        if tp_fin <= E["audio"]["true_peak"]:
            break
        teto += tp_fin - E["audio"]["true_peak"] + 0.3
        print(f"  true peak {tp_fin:.1f} dBTP após AAC; teto do limitador -{teto:.1f} dB e remux")
        audio = build_audio(cfg, pieces, cache, teto)
        tmp = final.with_suffix(".tmp.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(final), "-i", str(audio), "-map", "0:v", "-map", "1:a",
                        "-c:v", "copy", "-c:a", "aac", "-ar", str(E["audio"]["taxa"]), "-b:a", f"{Enc['audio_kbps']}k",
                        "-movflags", "+faststart", "-shortest", str(tmp)], check=True)
        tmp.replace(final)
    print("final:", final)
    leve = ROOT / "export_leve" / f"{cfg['arquivo']}_leve.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(final), "-c:v", "libx264", "-preset", "medium",
                    "-b:v", f"{Enc['leve_kbps']}k", "-maxrate", f"{int(Enc['leve_kbps'] * 1.3)}k",
                    "-bufsize", f"{Enc['leve_kbps'] * 2}k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart", str(leve)], check=True)
    print("leve:", leve)


if __name__ == "__main__":
    main()
