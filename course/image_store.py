"""Python callers share the same locked C++ inode implementation as afserver."""
import os
from pathlib import Path
import subprocess


def fs(*args, data=None, root=None):
    environment = None if root is None else dict(os.environ, IMAGE_LAB_ROOT=str(root))
    return subprocess.run(["af-image-fs", *map(str, args)], input=data,
                          stdout=subprocess.PIPE, check=True, env=environment).stdout


def entry(directory, name):
    return "/" + Path(directory).name + "/" + name


def read(directory, name, *, root=None):
    return fs("read", entry(directory, name), root=root)


def names(directory, *, root=None):
    return fs("list", "/" + Path(directory).name, root=root).decode().splitlines()
