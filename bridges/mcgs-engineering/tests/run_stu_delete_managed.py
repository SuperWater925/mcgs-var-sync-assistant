"""Build and test an isolated x86 managed catalog. No IPC, editor or MCS needed."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def fixture(name, driver, size, status_bound):
    labels = ('InputSTime', 'InputETime', 'InputUser1', 'InputUser2')
    objects = [dict(Name=text, Id=i, Kind=3) for i, text in enumerate(labels)]
    if status_bound:
        objects.append(dict(Name=name + '_通讯状态', Id=4, Kind=1))
    channels = [dict(Device=name, Tag='通讯状态', Index=-2, Target=name + '_通讯状态' if status_bound else '',
                     Id=4 if status_bound else 4294967295, Rw=0, Kind=1)]
    for n in range(size):
        tag = f'{driver}.TEST_{n}'
        var = dict(Name=name + '_' + tag.replace('.', '_'), Id=n+15, Kind=n%3+1)
        objects.append(var)
        channels.append(dict(Device=name, Tag=tag, Index=n, Target=var['Name'], Id=var['Id'], Rw=n%3, Kind=var['Kind']))
    return dict(Vars=objects, Channels=channels)


def run():
    src = ROOT / 'assets' / 'stu-native' / 'src'
    csc = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
    with tempfile.TemporaryDirectory(prefix='StuManagedChecks-') as workdir:
        work = Path(workdir)
        out = work / 'bin'
        env = dict(os.environ, TEMP=str(work), TMP=str(work), PYTHONDONTWRITEBYTECODE='1')
        def call(*argv):
            proc = subprocess.run(argv, check=True, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
            return proc.stdout.decode('utf-8-sig')
        log = call(sys.executable, '-B', '-X', 'utf8', src / 'build-engine.py', '--out', out)
        if len(log.strip().splitlines()) != 1:
            raise RuntimeError(log)
        dll = out / 'McgsStuBusinessEngine.dll'
        digest = hashlib.sha256(dll.read_bytes()).hexdigest()
        meta = json.loads((out / 'stu-engine-manifest.json').read_bytes())
        if digest != meta['sha256'].lower():
            raise ValueError('Assembly digest mismatch')
        harness = out / 'StuDeleteChecks.exe'
        call(csc, '/nologo', '/platform:x86', '/warnaserror+', '/codepage:65001', '/r:System.Core.dll',
             '/r:System.Web.Extensions.dll', '/r:'+str(dll), '/out:'+str(harness),
             ROOT / 'tests' / 'StuDeleteChecks.cs')
        specs = []
        for label, prefix, size, status in (('small', 'PLC.Tags', 8, True), ('unbound', 'PLC.Blocks', 20, False),
                                             ('tag', 'Application', 14, True)):
            f = work / (label + '.json')
            f.write_text(json.dumps(fixture('设备0', prefix, size, status)), encoding='utf-8')
            specs.append(f)
        evidence = json.loads(call(harness, *specs))
        if (evidence['passed'] != len(set(evidence['cases'])) or evidence['passed'] < 332
                or evidence['x86'] is not True):
            raise RuntimeError('Missing, duplicated or incomplete checks')
        print(json.dumps(dict(scope='synthetic_managed_only', checks=evidence['passed'],
                              native_action_executed=False, dll_sha256=digest)))


if __name__ == '__main__':
    run()
