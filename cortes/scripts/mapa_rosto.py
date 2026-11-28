#!/usr/bin/env python3
"""Mapa de layout por segundo: rosto em tela cheia ('cheia') ou webcam em quadradinho ('pip'),
com a caixa do rosto. Para vídeos em que a webcam alterna entre tela cheia e PiP.
Uso: python3 scripts/mapa_rosto.py brutos/YT02.mp4  ->  trabalho/YT02/rosto.json"""
import json, subprocess, sys
from pathlib import Path
import cv2, numpy as np
ROOT = Path(__file__).resolve().parent.parent
src = sys.argv[1]
W, H, S = 3840, 2160, 4          # decodifica em 960x540
w, h = W // S, H // S
det = cv2.FaceDetectorYN.create(str(ROOT / "trabalho/models/face_detection_yunet_2023mar.onnx"), "", (w, h), 0.6)
p = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-vf", f"fps=1,scale={w}:{h}:flags=area", "-f", "rawvideo",
                      "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
out, t = [], 0
while True:
    b = p.stdout.read(w * h * 3)
    if len(b) < w * h * 3:
        break
    fr = np.frombuffer(b, np.uint8).reshape(h, w, 3)
    _, f = det.detect(fr)
    if f is None or not len(f):
        out.append({"t": t, "estado": "sem_rosto"})
    else:
        x, y, fw, fh = [int(v) * S for v in max(f, key=lambda r: r[2] * r[3])[:4]]
        out.append({"t": t, "estado": "cheia" if fw * fh > 0.02 * W * H else "pip", "rosto": [x, y, fw, fh]})
    t += 1
iv = []
for s in out:
    if iv and iv[-1]["estado"] == s["estado"]:
        iv[-1]["fim"] = s["t"] + 1
    else:
        iv.append({"estado": s["estado"], "inicio": s["t"], "fim": s["t"] + 1})
vd = ROOT / "trabalho" / Path(src).stem
vd.mkdir(parents=True, exist_ok=True)
(vd / "rosto.json").write_text(json.dumps({"amostras": out, "intervalos": iv}, indent=1))
for i in iv:
    if i["fim"] - i["inicio"] >= 2:
        r = [s["rosto"] for s in out if i["inicio"] <= s["t"] < i["fim"] and s.get("rosto")]
        med = np.median(np.array(r), 0).astype(int).tolist() if r else None
        print(f"{i['inicio']:5d}-{i['fim']:5d}s {i['estado']:9s} rosto mediano {med}")
