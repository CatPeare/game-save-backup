# SaveGuard — Oyun Save Dosyaları Otomatik Yedekleyici

SaveGuard, bilgisayarındaki oyun save klasörlerini **asla taşımadan yalnızca kopyalayarak** hem `C:` hem `D:` disklerine (isteğe bağlı ek hedeflere) otomatik olarak yedekleyen modern Windows masaüstü uygulamasıdır.

## Özellikler

- **Çift Disk Yedekleme (`C:` ve `D:`):** Varsayılan olarak `C:\OyunSaveYedekleri` ve `D:\OyunSaveYedekleri` klasörlerine eşzamanlı yedek alır (hedefler ayarlardan değiştirilebilir).
- **Kopyalama Odaklı ve Atomik Güvenlik:** Orijinal save dosyalarına kesinlikle dokunmaz. Kopyalama önce `.staging_*` klasörüne yapılır, tamamlanınca tarih damgalı sürüm adına çevrilir.
- **Akıllı Değişiklik Algılama (SHA-256):** Dosya içeriklerinde gerçek bir değişiklik yoksa yeni yedek oluşturmaz; eski sürümler aynı dosyanın kopyalarıyla ezilmez. Hedef disklerden biri daha önce erişilemezse, tekrar bağlandığında eksik yedeği otomatik tamamlar.
- **Sürüm Saklama (Son 5 Sürüm):** Her oyun için en güncel kopya + **4 eski sürüm** (toplam 5 sürüm, ayarlardan değiştirilebilir) tutulur. En eski sürüm yalnızca yeni yedek eksiksiz tamamlandıktan sonra silinir.
- **Hibrit Oyun Save Keşfi & Oyun Hariç Tutma:**
  - Bilinen popüler PC oyunları kataloğu, `Documents\My Games`, `Saved Games` ve yayıncı klasörleri
  - Unreal Engine kod adı çözümleme (`SB` → *Stellar Blade*, `b1` → *Black Myth: Wukong*, `Pal` → *Palworld* vb.) ve Unity (`AppData\LocalLow`) algılama
  - Steam `userdata` tarama ve yüklü oyun adlarını `appmanifest_*.acf` dosyalarından çözümleme
  - Sunucu taraflı/online oyunlar (*Apex Legends, Fortnite, CS2* vb.) için `☁ Sunucu / Online` etiketi, hızlı seçim (*Hepsini Seç / Online Hariç Seç / Sadece Online Seç*) ve kalıcı **Yoksay** listesi
- **PC Açıldıktan 5 Dakika Sonra Sessiz Otomatik Çalışma:** Windows Görev Zamanlayıcı (*Task Scheduler*) üzerinden yönetici izni gerektirmeden düşük öncelikle (`Priority=7`) penceresiz çalışır ve değişiklik olduğunda Windows bildirimi gösterir.
- **Güvenli Geri Yükleme (Restore):** Üstüne yaz veya temiz (birebir) geri yükleme seçenekleri sunar; öncesinde mevcut save klasörünün `_pre_restore_*` güvenlik kopyasını alır.
- **Ek Korumalar:** Süreçler arası kilit (`backup.lock`), iç içe kaynak/hedef engelleme, düşük disk alanı koruması (`500 MB`), kilitli dosyada yeniden deneme ve Windows 260+ karakter uzun yol desteği.

## Klasör Yapısı Örneği

```text
D:\OyunSaveYedekleri\
└── Elden Ring\
    ├── 2026-12-24_10-30-00\
    │   ├── EldenRing\          ← Asıl save klasörünün birebir kopyası
    │   └── _backup_meta.json
    ├── 2026-12-22_21-15-00\
    ├── 2026-12-20_18-05-00\
    ├── 2026-12-18_14-10-00\
    └── 2026-12-15_22-40-00\
```

## Yeni Bir Bilgisayarda Kurulum (Tek Tık)

### Yöntem 1: Otomatik Kurulum (Önerilen)
Projeyi GitHub'dan indirip (ZIP veya `git clone`) klasördeki **`Kurulum.bat`** (veya doğrudan **`SaveGuard.bat`**) dosyasına çift tıklamanız yeterlidir:
1. Bilgisayarda **Python 3.10+** yoksa Windows `winget` ile Python 3.12'yi otomatik kurar.
2. `.venv` sanal ortamını oluşturur ve gerekli tek harici paket olan `customtkinter`'ı kurar.
3. İsterseniz masaüstüne **SaveGuard** kısayolu ekler ve uygulamayı açar.

### Yöntem 2: Python Gerektirmeyen Tek `.EXE`
Herhangi bir Windows PC'de hiç kurulum yapmadan çalıştırmak isterseniz geliştirme bilgisayarınızda **`BuildExe.bat`** dosyasına çift tıklayın:
- `dist\SaveGuard.exe` tek dosya uygulaması üretilir.
- Bu `.exe` dosyasını **GitHub Releases**'a yükleyebilir veya USB'ye kopyalayabilirsiniz; Görev Zamanlayıcı dahil tüm özellikler Python olmadan da çalışır.

## Otomatik 5 Dakika Başlangıç Görevini Aktifleştirme
1. `SaveGuard.bat` (veya `SaveGuard.exe`) ile uygulamayı açın.
2. Sol menüden **Ayarlar & Zamanlayıcı** sekmesine geçin.
3. `C:` / `D:` hedef yollarını ve gecikme süresini (`5` dakika) doğrulayıp **Görevi Kur / Güncelle** butonuna tıklayın.

## Geliştirme & Testler

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\pytest.exe -v
```
