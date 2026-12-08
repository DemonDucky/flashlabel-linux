#!/usr/bin/env python3
"""
PDF to TSPL converter for YXWL 318Pro thermal label printers.
Every PDF page becomes one label, scaled to fit and centered.
"""

import argparse
import dataclasses
import os
import re
import subprocess
import sys
import tempfile

LABEL_W_MM = 74
LABEL_H_MM = 105
GAP_MM = 3
DPI = 203.2
MM_PER_INCH = 25.4
POINTS_PER_INCH = 72

DEFAULT_DARKNESS = 12
DEFAULT_SPEED = 3
DEFAULT_THRESHOLD = 175
DARKNESS_RANGE = range(0, 16)
SPEED_RANGE = range(1, 7)
THRESHOLD_RANGE = range(1, 256)

TSPL_WHITE_BIT = "1"
TSPL_BLACK_BIT = "0"


@dataclasses.dataclass
class PrintSettings:
    darkness: int = DEFAULT_DARKNESS
    speed: int = DEFAULT_SPEED
    threshold: int = DEFAULT_THRESHOLD
    copies: int = 1


@dataclasses.dataclass
class Bitmap:
    width: int
    height: int
    packed_rows: bytes


def mm_to_dots(mm, dpi):
    return int(round(mm / MM_PER_INCH * dpi))


def read_page_sizes_pt(pdf_path):
    output = subprocess.run(
        ["pdfinfo", "-f", "1", "-l", "100000", pdf_path],
        capture_output=True, text=True, check=True,
    ).stdout
    page_size_line = re.compile(r"^Page\s+\d+\s+size:\s+([\d.]+)\s+x\s+([\d.]+)")
    sizes = [tuple(map(float, m.groups()))
             for m in map(page_size_line.match, output.splitlines()) if m]
    rotations = re.findall(r"^Page\s+\d+\s+rot:\s+(\d+)", output, re.MULTILINE)
    for index, rotation in enumerate(rotations):
        if int(rotation) % 180 == 90:
            width, height = sizes[index]
            sizes[index] = (height, width)
    return sizes


def fit_inside(src_w, src_h, max_w, max_h):
    scale = min(max_w / src_w, max_h / src_h)
    return max(1, int(src_w * scale)), max(1, int(src_h * scale))


def read_pgm(path):
    with open(path, "rb") as f:
        raw = f.read()
    header_fields = []
    position = 0
    while len(header_fields) < 4:
        while raw[position:position + 1].isspace():
            position += 1
        if raw[position:position + 1] == b"#":
            position = raw.index(b"\n", position)
            continue
        end = position
        while not raw[end:end + 1].isspace():
            end += 1
        header_fields.append(raw[position:end])
        position = end
    magic, width, height, max_value = header_fields
    if magic != b"P5" or int(max_value) != 255:
        raise ValueError(f"Unsupported PGM: {magic} max={max_value}")
    pixels = raw[position + 1:]
    return int(width), int(height), pixels


def render_page_gray(pdf_path, page_num, width, height, tmpdir):
    output_base = os.path.join(tmpdir, "page")
    subprocess.run(
        ["pdftoppm", "-gray", "-singlefile",
         "-f", str(page_num), "-l", str(page_num),
         "-scale-to-x", str(width), "-scale-to-y", str(height),
         pdf_path, output_base],
        check=True, stderr=subprocess.DEVNULL,
    )
    pgm_path = output_base + ".pgm"
    try:
        return read_pgm(pgm_path)
    finally:
        os.unlink(pgm_path)


def threshold_to_bitmap(width, height, gray_pixels, threshold):
    gray_to_bit = bytes(
        ord(TSPL_BLACK_BIT if level < threshold else TSPL_WHITE_BIT)
        for level in range(256)
    )
    bit_chars = gray_pixels.translate(gray_to_bit)
    row_bytes = (width + 7) // 8
    row_padding = TSPL_WHITE_BIT * (row_bytes * 8 - width)
    packed = bytearray()
    for row_start in range(0, width * height, width):
        row_bits = bit_chars[row_start:row_start + width].decode("ascii") + row_padding
        packed += int(row_bits, 2).to_bytes(row_bytes, "big")
    return Bitmap(width, height, bytes(packed))


def label_job_header(label_w_mm, label_h_mm, settings):
    return (
        f"SIZE {label_w_mm} mm,{label_h_mm} mm\r\n"
        f"GAP {GAP_MM} mm,0 mm\r\n"
        f"DIRECTION 0\r\n"
        f"REFERENCE 0,0\r\n"
        f"DENSITY {settings.darkness}\r\n"
        f"SPEED {settings.speed}\r\n"
    ).encode()


def label_page(bitmap, label_w_dots, label_h_dots, copies):
    paste_x = (label_w_dots - bitmap.width) // 2
    paste_y = (label_h_dots - bitmap.height) // 2
    row_bytes = (bitmap.width + 7) // 8
    return (
        b"CLS\r\n"
        + f"BITMAP {paste_x},{paste_y},{row_bytes},{bitmap.height},0,".encode()
        + bitmap.packed_rows
        + f"\r\nPRINT 1,{copies}\r\n".encode()
    )


def pdf_to_tspl(pdf_path, settings, label_w_mm=LABEL_W_MM, label_h_mm=LABEL_H_MM, dpi=DPI):
    label_w_dots = mm_to_dots(label_w_mm, dpi)
    label_h_dots = mm_to_dots(label_h_mm, dpi)
    page_sizes = read_page_sizes_pt(pdf_path)
    log(f"PDF has {len(page_sizes)} page(s), label {label_w_mm}x{label_h_mm}mm @ {dpi}dpi, "
        f"darkness={settings.darkness} speed={settings.speed} threshold={settings.threshold}")

    tspl = bytearray(label_job_header(label_w_mm, label_h_mm, settings))
    with tempfile.TemporaryDirectory() as tmpdir:
        for page_num, (page_w_pt, page_h_pt) in enumerate(page_sizes, start=1):
            width, height = fit_inside(page_w_pt, page_h_pt, label_w_dots, label_h_dots)
            gray = render_page_gray(pdf_path, page_num, width, height, tmpdir)
            bitmap = threshold_to_bitmap(*gray, settings.threshold)
            log(f"Page {page_num}: {bitmap.width}x{bitmap.height} dots")
            tspl += label_page(bitmap, label_w_dots, label_h_dots, settings.copies)
    return bytes(tspl)


def log(message):
    print(message, file=sys.stderr)


def parse_cups_options(options_text):
    return dict(
        option.split("=", 1) if "=" in option else (option, "true")
        for option in options_text.split()
    )


def option_in_range(options, name, allowed, default):
    value = options.get(name, "")
    if value.isdigit() and int(value) in allowed:
        return int(value)
    return default


def settings_from_cups(copies_arg, options_text):
    options = parse_cups_options(options_text)
    return PrintSettings(
        darkness=option_in_range(options, "Darkness", DARKNESS_RANGE, DEFAULT_DARKNESS),
        speed=option_in_range(options, "PrintSpeed", SPEED_RANGE, DEFAULT_SPEED),
        threshold=option_in_range(options, "Threshold", THRESHOLD_RANGE, DEFAULT_THRESHOLD),
        copies=int(copies_arg) if copies_arg.isdigit() else 1,
    )


def cups_filter_mode(argv):
    _, _job_id, _user, _title, copies_arg, options_text, *input_file = argv
    settings = settings_from_cups(copies_arg, options_text)

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp_path = tmp.name
        if input_file:
            with open(input_file[0], "rb") as f:
                tmp.write(f.read())
        else:
            tmp.write(sys.stdin.buffer.read())

    try:
        tspl = pdf_to_tspl(tmp_path, settings)
        log(f"Sending {len(tspl)} bytes")
        sys.stdout.buffer.write(tspl)
        sys.stdout.buffer.flush()
    finally:
        os.unlink(tmp_path)


def command_line_mode():
    parser = argparse.ArgumentParser(description="Convert PDF to TSPL for YXWL 318Pro")
    parser.add_argument("pdf_file", help="Input PDF")
    parser.add_argument("output", help="Output file, /dev/usb/lp0, or '-' for stdout")
    parser.add_argument("-x", "--width", type=float, default=LABEL_W_MM)
    parser.add_argument("-y", "--height", type=float, default=LABEL_H_MM)
    parser.add_argument("-d", "--dpi", type=float, default=DPI)
    parser.add_argument("-n", "--copies", type=int, default=1)
    parser.add_argument("--darkness", type=int, choices=DARKNESS_RANGE, default=DEFAULT_DARKNESS)
    parser.add_argument("--speed", type=int, choices=SPEED_RANGE, default=DEFAULT_SPEED)
    parser.add_argument("--threshold", type=int, choices=THRESHOLD_RANGE, default=DEFAULT_THRESHOLD,
                        metavar="1-255", help="gray levels below this print black")
    args = parser.parse_args()

    settings = PrintSettings(args.darkness, args.speed, args.threshold, args.copies)
    tspl = pdf_to_tspl(args.pdf_file, settings, args.width, args.height, args.dpi)
    if args.output == "-":
        sys.stdout.buffer.write(tspl)
    else:
        with open(args.output, "wb") as f:
            f.write(tspl)


if __name__ == "__main__":
    if len(sys.argv) in (6, 7):
        cups_filter_mode(sys.argv)
    else:
        command_line_mode()
