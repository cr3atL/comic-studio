import os
import sys
import numpy  # noqa: F401
import cv2  # noqa: F401
import torch  # noqa: F401

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from engines.inpaint import inpaint_image


def main():
    if len(sys.argv) < 6:
        sys.stderr.write("Usage: run_lama_cli.py <img_path> <mask_path> <out_path> <model_path> <engine>\n")
        sys.exit(2)
    img_path, mask_path, out_path, model_path, engine = sys.argv[1:6]
    with open(mask_path, "rb") as f:
        mask_bytes = f.read()
    inpaint_image(img_path, mask_bytes, out_path, model_path, engine=engine)


if __name__ == "__main__":
    main()
