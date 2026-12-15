# -*- coding: utf-8 -*-

import sys
import os
import shutil
import signal
import re
import time

import af

import mediainfo

from optparse import OptionParser

Extensions = ['jpg','jpeg','png','dpx','exr','tif','tiff']
TmpFiles = 'img.%07d.jpg'

Parser = OptionParser(
    usage="%prog [options] inputs\n"
          "Pattern examples = \"img.####.jpg\" or \"img.%04d.jpg\".\n"
          "Type \"%prog -h\" for help", version="%prog 1.0"
)

Parser.add_option('-i', '--inputs',     dest='inputs',      type  ='string', default='RESULT/JPG',help='Inputs')
Parser.add_option('-a', '--audio',      dest='audio',       type  ='string', default=None,        help='Audio file')
Parser.add_option('-n', '--cutname',    dest='cutname',     type  ='string', default='',          help='Cut name')
Parser.add_option('-s', '--skipnosrc',  dest='skipnosrc',   action='store_true', default=False,   help='Skip sources not found')
Parser.add_option('--flipversion',      dest='flipversion', action='store_true', default=False,   help='Find the lowest versions')
Parser.add_option('-z', '--zerover',    dest='zerover',     action='store_true', default=False,   help='Zero (v000) version priority')
Parser.add_option('--getcomments',      dest='getcomments', action='store_true', default=False,   help='Get comments from sequence.')
Parser.add_option('-f', '--fps',        dest='fps',         type  ='string', default='24',        help='FPS')
Parser.add_option('-r', '--resolution', dest='resolution',  type  ='string', default='1280x720',  help='Resolution: 1280x720')
Parser.add_option('-c', '--codec',      dest='codec',       type  ='string', default='h264_mid',  help='Codec')
Parser.add_option(      '--font',       dest='font' ,       type  ='string', default=None,        help='Annotations font')
Parser.add_option('--colorspace',       dest='colorspace',  type  ='string', default='auto',      help='Input images colorspace')
Parser.add_option('-o', '--outdir',     dest='outdir',      type  ='string', default='cut',       help='Output folder')
Parser.add_option('-u', '--afuser',     dest='afuser',      type  ='string', default='',          help='Afanasy user name')
Parser.add_option('--afservice',        dest='afservice',   type  ='string', default='movgen',    help='Afanasy service type')
Parser.add_option('--afcapacity',       dest='afcapacity',  type  ='int',    default=100,         help='Afanasy tasks capacity')
Parser.add_option('--afmaxtasks',       dest='afmaxtasks',  type  ='int',    default=-1,          help='Afanasy max running tasks')
Parser.add_option('--afperhost',        dest='afperhost',   type  ='int',    default=-1,          help='Afanasy max tasks per host')
Parser.add_option('--afmaxruntime',     dest='afmaxruntime',type  ='int',    default=120,         help='Afanasy max tasks run time')
Parser.add_option('-p', '--afpertask',  dest='afpertask',   type  ='int',    default=100,         help='Afanasy frames per task')
Parser.add_option('--afpaused',         dest='afpaused',    action='store_true', default=False,   help='Afanasy job paused')
Parser.add_option('-t', '--testonly',   dest='testonly',    action='store_true', default=False,   help='Test input only')
Parser.add_option('-V', '--verbose',    dest='verbose',     action='store_true', default=False,   help='Verbose')


def errExit(i_msg):
    print('{"error":"%s"},' % i_msg)
    print('{"status":"error"}]}')
    sys.exit(1)


def interrupt(signum, frame):
    errExit('Interrupt received')


def getFolderImages(i_folder):
    imgfiles = []
    for item in os.listdir(i_folder):
        valid = False
        for ext in Extensions:
            if item[-len(ext):].lower() == ext:
                valid = True
                break
        if valid:
            imgfiles.append(os.path.join(i_folder, item))
    return imgfiles

signal.signal(signal.SIGTERM, interrupt)
signal.signal(signal.SIGABRT, interrupt)
signal.signal(signal.SIGINT, interrupt)

print('{"cut":[')

(Options, args) = Parser.parse_args()

if len(args) < 1:
    errExit('Not enough arguments provided.')

Inputs = Options.inputs.split(',')
Inputs.reverse()
Shots = args
CutName = Options.cutname

if os.path.isfile(args[-1]):
    Shots = args[-1]
    if CutName == '':
        CutName = os.path.basename(Shots)
    with open(Shots) as f:
        Shots = f.readlines()

if len(Shots) < 2:
    errExit('Less than 2 shots provided.')

if CutName == '':
    CutName = os.path.basename(os.path.dirname(Shots[0]))

OutDir = Options.outdir + '/' + CutName
OutDir = os.path.normpath(OutDir)

movie_name = os.path.basename(CutName) + time.strftime('_%y-%m-%d_%H-%M-%S')
movie_name = os.path.join(Options.outdir, movie_name)

commands = []
task_names = []
cmd_prefix = os.path.join(os.path.dirname(sys.argv[0]), 'makeframe.py')
cmd_prefix = '"%s" "%s"' % (os.getenv('CGRU_PYTHONEXE', 'python'), os.path.normpath(cmd_prefix))
cmd_prefix += ' --mkdir'
cmd_prefix += ' -t "dailies"'
cmd_prefix += ' -r %s' % Options.resolution
cmd_prefix += ' -d "%s"' % time.strftime('%y-%m-%d')
cmd_prefix += ' --colorspace "%s"' % Options.colorspace
if Options.font:
    cmd_prefix += ' --font "%s"' % Options.font

file_counter = 0

for shot in Shots:
    shot = shot.strip()
    if len(shot) == 0:
        continue
    if shot[0] == '#':
        continue

    folder = None
    name = os.path.basename(shot)
    version = None

    for result_folder in Inputs:
        result_folder = os.path.join(shot, result_folder)
        if not os.path.isdir(result_folder):
            continue

        version = None

        for images_folder in sorted(os.listdir(result_folder)):

            if len(images_folder) == 0:
                continue

            if images_folder[0] in '._-':
                continue

            if not os.path.isdir(os.path.join(result_folder, images_folder)):
                continue

            ver = images_folder
            vdigits = re.findall(r'_v\d+', ver)
            if len(vdigits):
                vdigits = vdigits[0][1:]
                ver = ver[ver.find(vdigits):]
            else:
                ver = 'none'

            if ver == 'v000' and Options.zerover and not Options.flipversion:
                ver = 'z000'
            else:
                if version is not None:
                    if ver == 'none':
                        continue
                    if Options.flipversion:
                        if version <= ver:
                            continue
                    else:
                        if version >= ver:
                            continue

            images_folder = os.path.join(result_folder, images_folder)
            if len(getFolderImages(images_folder)) == 0:
                continue

            version = ver
            folder = images_folder

    if folder is None:
        if Options.skipnosrc:
            print('{"warning":"Input not found for: %s"},' % shot)
            continue
        else:
            errExit('Input not found for: %s' % shot)

    imgfiles = getFolderImages(folder)
    imgfiles.sort()

    nums = re.findall(r'\d+',imgfiles[0])
    if len(nums) == 0:
        errExit('Can`t find numbers in %s' % imgfiles[0])
    nums = nums[-1]
    sequence = imgfiles[0][:imgfiles[0].rfind(nums)]
    padding = len(nums)
    sequence += '%0' + str(padding) + 'd'
    sequence += imgfiles[0][imgfiles[0].rfind(nums)+padding:]
    frame_first = int(nums)
    nums = re.findall(r'\d+',imgfiles[-1])
    if len(nums) == 0:
        errExit('Can`t find numbers in %s' % imgfiles[-1])
    frame_last = int(nums[-1])

    print('{"sequence":"%s","first":%d,"last":%d,"count":%d},' % (sequence, frame_first, frame_last, len(imgfiles)))

    # Get comments:
    comments = None
    if Options.getcomments:
        obj = mediainfo.processExif(imgfiles[0])
        if obj and 'mediainfo' in obj:
            obj = obj['mediainfo']
            if 'exif' in obj:
                obj = obj['exif']
            if 'comments' in obj:
                comments = obj['comments']

    if comments is not None:
        print('{"comments":"%s"},' % comments)

    f = frame_first
    while f <= frame_last:
        num_frames = len(imgfiles)

        if num_frames > Options.afpertask:        
            num_frames = Options.afpertask

        if f + num_frames > frame_last:
            num_frames = frame_last - f + 1

        cmd = cmd_prefix
        cmd += ' --project "%s"' % CutName
        cmd += ' --shot "%s"' % name
        cmd += ' --ver "%s"' % version
        if comments is not None:
            cmd += ' --moviename ":"'
            cmd += ' --comments "%s"' % comments
        else:
            cmd += ' --moviename "%s"' % os.path.basename(movie_name)
        cmd += ' --frame_input %d' % f
        cmd += ' --frame_output %d' % file_counter
        cmd += ' --frames_num %d' % num_frames
        cmd += ' "%s"' % sequence
        output = os.path.join(OutDir, TmpFiles)
        cmd += ' "%s"' % output

        commands.append(cmd)
        task_names.append('%s: %d-%d' % (os.path.basename(sequence), f, f+num_frames-1))

        f += num_frames
        file_counter += num_frames


print('{"progress":"%d sequences found"},' % len(Shots))
print('{"progress":"%d files found"},' % file_counter)

cmd_encode = os.path.join(os.path.dirname(sys.argv[0]), 'makemovie.py')
cmd_encode = '"%s" "%s"' % (os.getenv('CGRU_PYTHONEXE', 'python'), os.path.normpath(cmd_encode))
cmd_encode += ' --fps %s' % Options.fps
cmd_encode += ' --codec %s' % Options.codec
if Options.audio is not None and os.path.isfile(Options.audio):
    cmd_encode += ' --audio "%s"' % Options.audio
cmd_encode += ' "%s"' % os.path.join(OutDir, TmpFiles)
cmd_encode += ' "%s"' % movie_name


# Afanasy job creation:
job = af.Job('CUT ' + CutName)
job.setMaxRunningTasks( Options.afmaxtasks)
job.setMaxRunTasksPerHost( Options.afperhost)
if Options.afuser != '': job.setUserName(Options.afuser)
if Options.afpaused: job.pause()

# Delete previous sequence block:
delete_name = None
if os.path.isdir(OutDir):
    delete_name = 'delete'
    block = af.Block( delete_name)
    block.setCapacity( 1)
    task = af.Task( delete_name + ' ' + os.path.basename( OutDir))
    task.setCommand('deletefiles "%s"' % OutDir)
    block.tasks.append(task)
    job.blocks.append(block)

# Convert block:
block = af.Block('convert', Options.afservice)
if delete_name: block.setDependMask( delete_name)
counter = 0
for cmd in commands:
    task = af.Task(task_names[counter])
    task.setCommand(cmd)
    block.tasks.append(task)
    counter += 1
    if Options.verbose: print(cmd)
block.setCapacity( Options.afcapacity)
block.setTasksMaxRunTime( Options.afmaxruntime)
job.blocks.append(block)

# Encode block:
block = af.Block('encode', Options.afservice)
block.setDependMask('convert')
block.setCapacity( Options.afcapacity)
task = af.Task('encode')
task.setCommand(cmd_encode)
block.tasks.append(task)
job.blocks.append(block)


if not Options.testonly:
    if not job.send():
        errExit('Can`t send job to server.')

print('{"status":"success"}]}')
