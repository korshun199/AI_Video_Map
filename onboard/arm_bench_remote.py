"""Точечная настройка или возврат стендового профиля TBF81, без ARM и перезапуска."""
import argparse,base64,json,subprocess,time
from pathlib import Path
from pymavlink import mavutil
from fc_snapshot import temperature

parser=argparse.ArgumentParser()
parser.add_argument('action',choices=['apply','restore'])
parser.add_argument('snapshot')
args=parser.parse_args()
backup=json.loads(base64.b64decode(args.snapshot).decode('utf-8'))
old={k:v['value'] for k,v in backup['params'].items()}
desired=dict(old,FS_GCS_ENABLE=5,FS_OPTIONS=int(old['FS_OPTIONS']) & ~16,
             ARMING_SKIPCHK=int(old['ARMING_SKIPCHK']) | 64,FS_THR_ENABLE=0)
order=['FS_GCS_ENABLE','FS_OPTIONS','ARMING_SKIPCHK','FS_THR_ENABLE']
if args.action=='restore': order=list(reversed(order))
start=old if args.action=='apply' else desired
finish=desired if args.action=='apply' else old
maximum=temperature()
ports=sorted(Path('/dev/serial/by-id').glob('usb-ArduPilot_AIVM-TBF81-QMC_*'))
if len(ports)!=1 or ports[0].name!=backup['board']: raise RuntimeError('Подключён не тот полётник')
used=subprocess.run(['fuser',str(ports[0])],capture_output=True,timeout=2)
if used.returncode!=1: raise RuntimeError('Порт занят или его занятость неизвестна')
m=mavutil.mavlink_connection(str(ports[0]),baud=115200,source_system=250,autoreconnect=False)
try:
    hb=m.wait_heartbeat(timeout=8)
    if hb is None or hb.autopilot!=mavutil.mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA or hb.type!=mavutil.mavlink.MAV_TYPE_QUADROTOR or hb.base_mode & 128: raise RuntimeError('Нет свежего DISARM от ArduCopter')
    target=(hb.get_srcSystem(),hb.get_srcComponent())
    if list(target)!=backup['target']: raise RuntimeError('ID полётника изменился')
    def read(name):
        """Считать параметр и немедленно остановиться при ARM или перегреве."""
        global maximum
        for _ in range(3):
            m.mav.param_request_read_send(*target,name.encode('ascii'),-1)
            end=time.monotonic()+1.5
            while time.monotonic()<end:
                maximum=max(maximum,temperature())
                x=m.recv_match(blocking=True,timeout=.25)
                if x is None or (x.get_srcSystem(),x.get_srcComponent())!=target: continue
                if x.get_type()=='HEARTBEAT' and x.base_mode & 128: raise RuntimeError('Обнаружен ARM, настройка остановлена')
                if x.get_type()=='PARAM_VALUE' and x.param_id==name: return x
        raise RuntimeError('Не получен параметр '+name)
    def require_disarmed():
        """Получить непосредственно перед записью новый HEARTBEAT DISARM."""
        global maximum
        end=time.monotonic()+3
        while time.monotonic()<end:
            maximum=max(maximum,temperature())
            x=m.recv_match(blocking=True,timeout=.25)
            if x is None or (x.get_srcSystem(),x.get_srcComponent())!=target: continue
            if x.get_type()=='HEARTBEAT':
                if x.base_mode & 128: raise RuntimeError('Обнаружен ARM, настройка остановлена')
                return
        raise RuntimeError('Нет свежего HEARTBEAT DISARM перед записью')
    # Перед записью сверяем весь ранее считанный профиль и типы параметров.
    for name in old:
        x=read(name)
        if abs(x.param_value-start[name])>1e-6 or x.param_type!=backup['params'][name]['type']:
            raise RuntimeError(f'Параметр {name} изменился, настройка остановлена')
    for name in order:
        if start[name]==finish[name]: continue
        x=read(name)
        if abs(x.param_value-start[name])>1e-6: raise RuntimeError(f'{name} изменился до записи')
        require_disarmed()
        print(f'[Запись] {name}: {start[name]:g} -> {finish[name]:g}',flush=True)
        m.mav.param_set_send(*target,name.encode('ascii'),float(finish[name]),x.param_type)
        # При отсутствии подтверждения запись повторно не посылаем.
        end=time.monotonic()+4
        accepted=False
        while time.monotonic()<end:
            maximum=max(maximum,temperature())
            msg=m.recv_match(blocking=True,timeout=.25)
            if msg is None or (msg.get_srcSystem(),msg.get_srcComponent())!=target: continue
            if msg.get_type()=='HEARTBEAT' and msg.base_mode & 128: raise RuntimeError('Обнаружен ARM после записи')
            if msg.get_type()=='PARAM_VALUE' and msg.param_id==name and abs(msg.param_value-finish[name])<1e-6:
                accepted=True
                break
        if not accepted: raise RuntimeError(f'Нет подтверждения {name}; повтор не выполнялся')
        if abs(read(name).param_value-finish[name])>1e-6: raise RuntimeError(f'Повторное чтение {name} не совпало')
        print(f'[Подтверждено] {name}={finish[name]:g}',flush=True)
    for name in old:
        if abs(read(name).param_value-finish[name])>1e-6: raise RuntimeError(f'Итоговое значение {name} не совпало')
    print(f'[Итог] Профиль {args.action} прочитан повторно; максимум температуры {maximum:.1f} °C',flush=True)
finally:
    m.close()
