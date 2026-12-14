"""mutmut's output with each carriage return turned into a newline, passed on as soon as it is read.

mutmut redraws its counter with carriage returns; the progress filter reads lines. `tr '\\r' '\\n'` did the same but
block-buffers what it writes to a pipe: with one worker mutmut redraws the counter once per mutant, and its lines waited
in tr's buffer for hours. Unbuffered reads and writes keep each redraw moving. Standard library only."""

import os


def main():
    while True:
        data = os.read(0, 65536)
        if not data:
            return
        data = data.replace(b"\r", b"\n")
        while data:
            data = data[os.write(1, data):]


if __name__ == "__main__":
    main()
