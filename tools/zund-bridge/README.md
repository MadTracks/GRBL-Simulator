# GRBL-Plotter → Zünd (HP-GL) köprüsü

Varsayılan kip **kuru çalıştırma**: Zünd'e hiçbir şey gönderilmez, üretilen HP-GL `logs\*.hpgl` dosyasına yazılır.

## Kurulum
```
pip install pyserial        # yalnızca canlı seri bağlantı için
```

## 1) Zünd'süz deneme (önce bunu yapın)
```
python test_dryrun.py                 # otomatik test, GRBL-Plotter gerekmez
python zund_bridge.py                 # köprüyü başlat (127.0.0.1:8100)
```
GRBL-Plotter → seri bağlantı → **Ethernet kullan**, IP `127.0.0.1`, port `8100` → Connect.
Bir iş çalıştırın, `logs\` altındaki `.hpgl` ve `.log` dosyalarını inceleyin.

## 2) Sahada: Zünd'e bağlanma (sırayla)
```
python zund_bridge.py --list-ports
python zund_bridge.py --live --zund-serial COM1 --baud 9600 --flow rtscts --send "IN;"
```
`--send` tek komut gönderir ve Zünd'ün cevabını 3 sn dinleyip `logs\` içine yazar. Cevap/hata gelirse protokol hakkında ilk ipucunu verir.
Sonra köprüyü canlı başlatın (bıçak yerine kalem, düşük hız, kâğıt üzerinde):
```
python zund_bridge.py --live --zund-serial COM1 --baud 9600 --flow rtscts
```
`YES` onayı istenir. Ethernet için `--zund-tcp IP:PORT`.

## Güvenlik özellikleri
- Çalışma alanı sınırı (`bounds`, config.json). Dışına çıkış → `ALARM:2`, satır gönderilmez; `$X` ile açılır.
- Jog (`$J=`) göreli; `G10 L20`, `G92`, `G54-59` makineyi **hareket ettirmez**, yalnızca ofset günceller.
- Yaylar doğru parçalarına bölünür. G0 hareketlerinde kalem/bıçak her zaman kaldırılır.
- Zünd yavaşsa GRBL-Plotter'a `ok` geç dönülür (geri basınç); `Run/Idle` tahmini süreye göre raporlanır.
- Soft reset (0x18) kuyruğu boşaltır ve `abort_cmds` gönderir.

## BİLİNEN SINIRLAR (gerçek makinede doğrulanmalı)
- Zünd'ün HP-GL kabul edip etmediği, `IN;`/`SP1;` etkisi, baud/akış denetimi **doğrulanmadı** — hepsi config.
- **Konum ve "hareket bitti" bilgisi tahmindir** (komut mesafesi / hız). Zünd'den gerçek konum okunmuyor. Bu nedenle GRBL-Plotter kamera hizalaması gerçek makinede güvenilir çalışmayabilir; konum sorgusu (ör. `OA;`) desteklenirse eklenecek.
- `!` (hold) yalnızca yeni komut göndermeyi durdurur; Zünd'ün zaten aldığı tamponu durduramaz. Acil durdurma için makinenin kendi düğmesi kullanılmalıdır.
- `$H` makineye home göndermez, konumu `home_mpos` varsayar.
