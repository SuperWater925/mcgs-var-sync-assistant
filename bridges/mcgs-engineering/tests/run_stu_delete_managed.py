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
    objects = [dict(Name='$Clock', Id=size + 8, Kind=3), dict(Name='Reserved', Id=size + 9, Kind=2, IsSystem=True)]
    status_id = size + 10
    if status_bound:
        objects.append(dict(Name='LinkOk', Id=status_id, Kind=2))
    channels = [dict(Device=name, Tag='Link state', Index=-2, Target='LinkOk' if status_bound else '',
                     Id=status_id if status_bound else 4294967295, Rw=0, Kind=1)]
    names = (name + '_通讯状态', '!通信状态', '@Override', 'InputUser1')
    for n in range(size):
        tag = f'{driver}.TEST_{n}'
        var = dict(Name=names[n] if n < len(names) else name + '_' + tag.replace('.', '_'), Id=n, Kind=n%3+1)
        objects.append(var)
        channels.append(dict(Device=name, Tag=tag, Index=n, Target=var['Name'], Id=var['Id'], Rw=n%3, Kind=var['Kind']))
    return dict(Vars=objects, Channels=channels)


def verify_evidence(evidence, specs):
    cases = evidence['cases']
    if (not isinstance(cases, list) or not cases or not all(isinstance(case, str) and case for case in cases)
            or type(evidence['passed']) is not int or evidence['passed'] != len(cases) or len(cases) != len(set(cases))
            or not specs or evidence['completed_fixtures'] != [spec.stem for spec in specs]
            or evidence['x86'] is not True or evidence['native_action_executed'] is not False):
        raise RuntimeError('Missing, duplicated or incomplete checks')


def run():
    src = ROOT / 'assets' / 'stu-native' / 'src'
    csc = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
    with tempfile.TemporaryDirectory(prefix='StuManagedChecks-') as workdir:
        work = Path(workdir)
        out = work / 'bin'
        env = dict(os.environ, TEMP=str(work), TMP=str(work), USERPROFILE=str(work), APPDATA=str(work),
                   LOCALAPPDATA=str(work), PYTHONDONTWRITEBYTECODE='1')
        def call(*argv):
            proc = subprocess.run(argv, cwd=work, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                                  stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
            if proc.returncode:
                raise RuntimeError(proc.stdout.decode('utf-8-sig', errors='replace'))
            return proc.stdout.decode('utf-8-sig')
        call(sys.executable, '-B', '-X', 'utf8', '-I', src / 'build-engine.py', '--out', out)
        dll = out / 'McgsStuBusinessEngine.dll'
        digest = hashlib.sha256(dll.read_bytes()).hexdigest()
        meta = json.loads((out / 'stu-engine-manifest.json').read_bytes())
        if digest != meta['sha256'].lower():
            raise ValueError('Assembly digest mismatch')
        harness = out / 'StuDeleteChecks.exe'
        call(csc, '/nologo', '/platform:x86', '/optimize+', '/debug-', '/warnaserror+', '/codepage:65001', '/r:System.Core.dll',
             '/r:System.Web.Extensions.dll', '/r:'+str(dll), '/out:'+str(harness),
             ROOT / 'tests' / 'StuDeleteChecks.cs')
        specs = []
        for label, prefix, size, status in (('small', 'CPU-02.Tags', 8, True), ('unbound', 'Line-A.Blocks', 20, False),
                                             ('tag', '控制器.区域', 14, True)):
            f = work / (label + '.json')
            f.write_text(json.dumps(fixture('-Line ' + label, prefix, size, status)), encoding='utf-8')
            specs.append(f)
        evidence = json.loads(call(harness, *specs))
        verify_evidence(evidence, specs)
        print(json.dumps(dict(scope='synthetic_managed_only', checks=evidence['passed'],
                              native_action_executed=evidence['native_action_executed'], dll_sha256=digest)))


if __name__ == '__main__':
    run()
