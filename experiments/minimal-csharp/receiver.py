"""Optional final layer only: no beamic imports, GUI, fitting or saved images."""
import json
import mmap
import sys
import time

import numpy as np


def main():
    config = json.loads(sys.stdin.readline())
    count = config['width'] * config['height']
    with mmap.mmap(-1, config['size'], tagname=config['map'], access=mmap.ACCESS_READ) as mapping:
        print('ready', flush=True)
        for line in sys.stdin:
            sequence, offset, first, middle, last, started = line.split()
            sequence, offset = int(sequence), int(offset)
            before = int(np.ndarray((1,), dtype='<i8', buffer=mapping, offset=offset)[0])
            began = time.perf_counter_ns()
            pixels = np.ndarray((count,), dtype=config.get('dtype', '<f8'), buffer=mapping, offset=offset + 8).copy()
            elapsed = (time.perf_counter_ns() - began) / 1e6
            after = int(np.ndarray((1,), dtype='<i8', buffer=mapping, offset=offset)[0])
            valid = before == after == sequence and sequence % 2 == 0
            valid = valid and (pixels[0], pixels[count // 2], pixels[-1]) == (float(first), float(middle), float(last))
            print(json.dumps({'started_ticks': int(started), 'valid': bool(valid), 'copy_ms': elapsed}), flush=True)


if __name__ == '__main__':
    main()
