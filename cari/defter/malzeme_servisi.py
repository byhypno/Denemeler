"""Malzeme kataloğu: alış fiyatı geçmişi, son fiyat, zam tespiti, malzeme eşleme ve birleştirme.

Fiyat HAFIZASI ayrı bir tabloda tutulmaz; fiş kalemlerinden (iptal edilmemiş belgeler) hesaplanır, bu yüzden kalem
iptal/düzeltmeleriyle her zaman tutarlıdır. "Son fiyat" = belge tarihine göre (eşitse belge sırasına göre) EN SON alış.
Birim fiyat = kalemde girilen birim fiyat; yoksa tutar ÷ miktar. Kalem tutarları fişte yazan (çoğunlukla KDV hariç) tutarlardır.
"""
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q

from . import metin
from .models import Belge, BelgeKalem, Malzeme

KURUS = Decimal(1)


def birim_fiyat(kalem) -> Decimal:
    """Kalemin birim fiyatı, KURUŞ cinsinden (Decimal, 4 hane)."""
    if kalem.birim_fiyat:                               # 0 / boş: tutar ÷ miktar kullanılır
        f = Decimal(kalem.birim_fiyat) * 100
    else:
        f = Decimal(kalem.tutar_kurus) / Decimal(kalem.miktar)
    return f.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _degisim(yeni: Decimal, eski: Decimal):
    """{"yon","yuzde"} (yuzde bir ondalık) ya da None. Kuruşun altındaki fark 'yatay' sayılır."""
    if eski is None or eski <= 0:                       # fiyatı 0 olan eski kayıt: oran tanımsız (sıfıra bölme olmasın)
        return None
    fark = yeni - eski
    if abs(fark) < Decimal("0.5"):
        return {"yon": "yatay", "yuzde": Decimal(0)}
    yuzde = (abs(fark) * 100 / eski).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return {"yon": "yukari" if fark > 0 else "asagi", "yuzde": yuzde}


def _kalemler(malzeme=None):
    # yalnızca ALIŞ kalemleri fiyat hafızasına girer; iade kalemleri alış fiyatı değildir
    qs = (BelgeKalem.objects.filter(belge__iptal=False, belge__tur__in=(Belge.Tur.ALIS_FISI, Belge.Tur.ALIS_FATURASI), malzeme__isnull=False)
          .select_related("belge", "belge__cari", "malzeme"))
    if malzeme is not None:
        qs = qs.filter(malzeme=malzeme)
    return sorted(qs, key=lambda k: (k.belge.tarih, k.belge_id, k.sira, k.pk))


def _satir(k, onceki_fiyat):
    f = birim_fiyat(k)
    return {"kalem": k, "tarih": k.belge.tarih, "cari": k.belge.cari, "belge": k.belge, "miktar": k.miktar,
            "birim": k.birim or k.malzeme.birim, "fiyat": f, "tutar_kurus": k.tutar_kurus, "degisim": _degisim(f, onceki_fiyat)}


def fiyat_gecmisi(malzeme):
    """Malzemenin alışları, eskiden yeniye. Her satırda bir ÖNCEKİ alışa göre değişim (tedarikçiden bağımsız)."""
    satirlar, onceki = [], None
    for k in _kalemler(malzeme):
        s = _satir(k, onceki)
        satirlar.append(s)
        onceki = s["fiyat"]
    return satirlar


def ozet_tablo():
    """{malzeme_id: {"son","onceki","degisim","adet","toplam_kurus","en_dusuk","en_yuksek"}} — tüm malzemeler tek geçişte."""
    gruplar = defaultdict(list)
    for k in _kalemler():
        gruplar[k.malzeme_id].append(k)
    sonuc = {}
    for mid, ks in gruplar.items():
        fiyatlar = [birim_fiyat(k) for k in ks]
        son = _satir(ks[-1], fiyatlar[-2] if len(ks) > 1 else None)
        onceki = _satir(ks[-2], None) if len(ks) > 1 else None
        sonuc[mid] = {"son": son, "onceki": onceki, "degisim": son["degisim"], "adet": len(ks),
                      "toplam_kurus": sum(k.tutar_kurus for k in ks), "en_dusuk": min(fiyatlar), "en_yuksek": max(fiyatlar)}
    return sonuc


def katla_haritasi():
    """{katla(ad): Malzeme} — çok kalemli bir kayıtta tabloyu her kalem için baştan taramamak için BİR kez kurulur."""
    return {metin.katla(m.ad): m for m in Malzeme.objects.all()}


def malzeme_bul_veya_olustur(ad, birim="", harita=None):
    """Açıklamaya (büyük/küçük harf ve aksan farkı yok sayılarak) uyan malzemeyi bulur; yoksa kategorisiz yeni malzeme açar.
    `harita` verilirse (katla_haritasi) tablo taranmaz; yeni malzeme haritaya da eklenir."""
    ad = " ".join((ad or "").split())[:200]
    anahtar = metin.katla(ad)
    if harita is None:
        harita = katla_haritasi()
    m = harita.get(anahtar)
    if m is not None:
        while m.birlestirildi_id:                      # birleştirilmiş eski ad yazılırsa kayıt birleştirildiği malzemeye gider
            m = m.birlestirildi
        return m, False
    m = Malzeme.objects.create(ad=ad, birim=(birim or "")[:20])
    harita[anahtar] = m
    return m, True


def hafiza_verisi():
    """Fiş formu için: aktif malzemeler ve son alış bilgisi (JS ipucu ve zam uyarısı bunu kullanır)."""
    ozet = ozet_tablo()
    veri = []
    for m in metin.turkce_sirala(Malzeme.objects.filter(aktif=True), lambda m: m.ad):
        o = ozet.get(m.pk)
        d = {"ad": m.ad, "birim": m.birim}
        if o:
            s = o["son"]
            d.update(fiyat=f"{s['fiyat'] / 100:.4f}", tarih=f"{s['tarih']:%d.%m.%Y}", cari=s["cari"].unvan)
        veri.append(d)
    return veri


def zam_uyarilari(kalemler):
    """Yeni kaydedilen kalemleri, kendilerinden ÖNCEKİ alışla karşılaştırır. Dönüş: yalnızca ZAM olanlar
    [{"malzeme","onceki","yeni","yuzde","onceki_cari","onceki_tarih"}]"""
    uyarilar = []
    for k in kalemler:
        gecmis = fiyat_gecmisi(k.malzeme)
        idx = next((i for i, s in enumerate(gecmis) if s["kalem"].pk == k.pk), None)
        if idx is None or idx == 0:
            continue
        s, o = gecmis[idx], gecmis[idx - 1]
        d = s["degisim"]
        if d and d["yon"] == "yukari":
            uyarilar.append({"malzeme": k.malzeme, "onceki": o["fiyat"], "yeni": s["fiyat"], "yuzde": d["yuzde"],
                             "onceki_cari": o["cari"], "onceki_tarih": o["tarih"]})
    return uyarilar


@transaction.atomic
def birlestir(kaynak, hedef):
    """`kaynak` malzemenin tüm kalemlerini `hedef`e taşır; kaynak pasif yapılır (silinmez, günlükte kalır)."""
    if kaynak.pk == hedef.pk:
        raise ValueError("Bir malzeme kendisiyle birleştirilemez.")
    for k in BelgeKalem.objects.filter(malzeme=kaynak):
        k.malzeme = hedef
        k.save()
    kaynak.aktif = False
    kaynak.birlestirildi = hedef
    kaynak.save()
    for m in Malzeme.objects.filter(birlestirildi=kaynak):      # zincir kısalsın: eskiden kaynağa birleşenler de hedefe bağlanır
        m.birlestirildi = hedef
        m.save()
    if not hedef.birim and kaynak.birim:
        hedef.birim = kaynak.birim
        hedef.save()
    return hedef


def yuzde_metni(yuzde) -> str:
    return f"{yuzde}".replace(".", ",")


# ---------------------------------------------------------------- Dışarı aktarma (Excel)
KALEM_TURLERI = (Belge.Tur.ALIS_FISI, Belge.Tur.ALIS_FATURASI, Belge.Tur.IADE)


def kalem_dokumu(cari=None, bas=None, bit=None, kategori=None):
    """Fiş kalemlerinin düz listesi (iptal edilmemiş alış fişi/faturası ve iade). Eskiden yeniye.
    Her satır: tarih, cari, tur, iade, evrak_no, harici_no, malzeme, kategori, miktar, birim, fiyat_kurus (Decimal), tutar_kurus."""
    qs = (BelgeKalem.objects.filter(belge__iptal=False, belge__tur__in=KALEM_TURLERI)
          .select_related("belge", "belge__cari", "malzeme", "malzeme__kategori"))
    if cari is not None:
        qs = qs.filter(belge__cari=cari)
    if bas:
        qs = qs.filter(belge__tarih__gte=bas)
    if bit:
        qs = qs.filter(belge__tarih__lte=bit)
    if kategori == "yok":
        qs = qs.filter(Q(malzeme__isnull=True) | Q(malzeme__kategori__isnull=True))
    elif kategori:
        qs = qs.filter(malzeme__kategori_id=kategori)
    satirlar = []
    for k in sorted(qs, key=lambda k: (k.belge.tarih, k.belge_id, k.sira, k.pk)):
        b, m = k.belge, k.malzeme
        satirlar.append({
            "tarih": b.tarih, "cari": b.cari.unvan, "tur": b.get_tur_display(), "iade": b.tur == Belge.Tur.IADE,
            "evrak_no": b.evrak_no, "harici_no": b.harici_evrak_no,
            "malzeme": (m.ad if m else k.aciklama), "kategori": (m.kategori.ad if m and m.kategori else ""),
            "miktar": Decimal(k.miktar), "birim": k.birim or (m.birim if m else ""), "fiyat_kurus": birim_fiyat(k), "tutar_kurus": k.tutar_kurus})
    return satirlar


def malzeme_ozeti(satirlar):
    """Aynı malzemenin satırlarını toplar: alınan/iade/net miktar ve tutar, ortalama-son-en düşük-en yüksek alış fiyatı, ilk-son tarih,
    tedarikçiler. Türkçe alfabe sırasıyla."""
    gruplar = {}
    for r in satirlar:
        gruplar.setdefault(metin.katla(r["malzeme"]), []).append(r)
    ozet = []
    for rows in gruplar.values():
        alis = [r for r in rows if not r["iade"]]
        iade = [r for r in rows if r["iade"]]
        a_mik = sum((r["miktar"] for r in alis), Decimal(0))
        a_tut = sum(r["tutar_kurus"] for r in alis)
        fiyatlar = [r["fiyat_kurus"] for r in alis]
        birimler = [r["birim"] for r in rows if r["birim"]]
        ozet.append({
            "malzeme": rows[0]["malzeme"], "kategori": next((r["kategori"] for r in rows if r["kategori"]), ""),
            "birim": max(set(birimler), key=birimler.count) if birimler else "",
            "alis_sayisi": len(alis), "alis_miktar": a_mik, "alis_tutar_kurus": a_tut,
            "iade_miktar": sum((r["miktar"] for r in iade), Decimal(0)), "iade_tutar_kurus": sum(r["tutar_kurus"] for r in iade),
            "ort_fiyat_kurus": (Decimal(a_tut) / a_mik).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if a_mik else None,
            "son_fiyat_kurus": fiyatlar[-1] if fiyatlar else None,
            "en_dusuk_kurus": min(fiyatlar) if fiyatlar else None, "en_yuksek_kurus": max(fiyatlar) if fiyatlar else None,
            "ilk_tarih": min(r["tarih"] for r in rows), "son_tarih": max(r["tarih"] for r in rows),
            "tedarikciler": ", ".join(metin.turkce_sirala({r["cari"] for r in rows})),
        })
    return metin.turkce_sirala(ozet, anahtar=lambda o: o["malzeme"])


def kalem_xlsx(satirlar, baslik="Malzeme listesi") -> bytes:
    """Üç sayfa: 'Tedarikçiye göre' (her tedarikçinin malzemeleri, altında tedarikçi toplamı), 'Malzeme özeti' (malzeme başına, tüm tedarikçiler) ve
    'Tüm kalemler' (fiş fiş ayrıntı, tedarikçiye göre sıralı). Tutarlar tam kuruş."""
    from io import BytesIO

    import openpyxl
    from openpyxl.styles import Font, PatternFill

    from .odeme_listesi import PARA_BICIMI, _lira, _yaz

    def basliklar(ws, satir, metinler):
        for i, b in enumerate(metinler, start=1):
            _yaz(ws, satir, i, b, kalin=True, doldur="DDE6F0")

    def sayi(ws, satir, sutun, deger, bicim):
        h = ws.cell(row=satir, column=sutun, value=deger)
        h.number_format = bicim
        return h

    MIKTAR = "#,##0.###"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Malzeme özeti"
    _yaz(ws, 1, 1, baslik, kalin=True)
    ws["A1"].font = Font(bold=True, size=13)
    ozet = malzeme_ozeti(satirlar)
    basliklar(ws, 3, ["Malzeme", "Kategori", "Birim", "Alış sayısı", "Alınan miktar", "Alınan tutar (₺)", "Ortalama birim fiyat (₺)", "Son birim fiyat (₺)",
                      "En düşük fiyat (₺)", "En yüksek fiyat (₺)", "İade miktar", "İade tutar (₺)", "Net miktar", "Net tutar (₺)",
                      "İlk tarih", "Son tarih", "Tedarikçi"])
    r = 4
    for o in ozet:
        _yaz(ws, r, 1, o["malzeme"]); _yaz(ws, r, 2, o["kategori"]); _yaz(ws, r, 3, o["birim"])
        ws.cell(row=r, column=4, value=o["alis_sayisi"])
        sayi(ws, r, 5, o["alis_miktar"], MIKTAR)
        sayi(ws, r, 6, _lira(o["alis_tutar_kurus"]), PARA_BICIMI)
        for sut, anahtar in ((7, "ort_fiyat_kurus"), (8, "son_fiyat_kurus"), (9, "en_dusuk_kurus"), (10, "en_yuksek_kurus")):
            if o[anahtar] is not None:
                sayi(ws, r, sut, Decimal(o[anahtar]) / 100, "#,##0.00##")
        sayi(ws, r, 11, o["iade_miktar"], MIKTAR)
        sayi(ws, r, 12, _lira(o["iade_tutar_kurus"]), PARA_BICIMI)
        sayi(ws, r, 13, o["alis_miktar"] - o["iade_miktar"], MIKTAR)
        sayi(ws, r, 14, _lira(o["alis_tutar_kurus"] - o["iade_tutar_kurus"]), PARA_BICIMI)
        sayi(ws, r, 15, o["ilk_tarih"], "DD.MM.YYYY"); sayi(ws, r, 16, o["son_tarih"], "DD.MM.YYYY")
        _yaz(ws, r, 17, o["tedarikciler"])
        r += 1
    _yaz(ws, r, 1, "TOPLAM", kalin=True)
    sayi(ws, r, 6, _lira(sum(o["alis_tutar_kurus"] for o in ozet)), PARA_BICIMI).font = Font(bold=True)
    sayi(ws, r, 12, _lira(sum(o["iade_tutar_kurus"] for o in ozet)), PARA_BICIMI).font = Font(bold=True)
    sayi(ws, r, 14, _lira(sum(o["alis_tutar_kurus"] - o["iade_tutar_kurus"] for o in ozet)), PARA_BICIMI).font = Font(bold=True)
    ws.freeze_panes = "B4"
    for i, g in enumerate([40, 18, 8, 10, 14, 16, 18, 16, 16, 16, 12, 14, 12, 16, 12, 12, 36], start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = g

    wt = wb.create_sheet("Tedarikçiye göre", 0)
    _yaz(wt, 1, 1, baslik, kalin=True)
    wt["A1"].font = Font(bold=True, size=13)
    basliklar(wt, 3, ["Tedarikçi", "Malzeme", "Kategori", "Birim", "Alış sayısı", "Alınan miktar", "Alınan tutar (₺)", "Ortalama birim fiyat (₺)",
                      "Son birim fiyat (₺)", "En düşük fiyat (₺)", "En yüksek fiyat (₺)", "İade miktar", "İade tutar (₺)", "Net miktar", "Net tutar (₺)",
                      "İlk tarih", "Son tarih"])
    r = 4
    ara_dolgu = PatternFill("solid", fgColor="F1F5F9")
    genel_alis = genel_iade = 0
    for cari_adi in metin.turkce_sirala({k["cari"] for k in satirlar}):
        o_liste = malzeme_ozeti([k for k in satirlar if k["cari"] == cari_adi])
        for o in o_liste:
            _yaz(wt, r, 1, cari_adi); _yaz(wt, r, 2, o["malzeme"]); _yaz(wt, r, 3, o["kategori"]); _yaz(wt, r, 4, o["birim"])
            wt.cell(row=r, column=5, value=o["alis_sayisi"])
            sayi(wt, r, 6, o["alis_miktar"], MIKTAR)
            sayi(wt, r, 7, _lira(o["alis_tutar_kurus"]), PARA_BICIMI)
            for sut, anahtar in ((8, "ort_fiyat_kurus"), (9, "son_fiyat_kurus"), (10, "en_dusuk_kurus"), (11, "en_yuksek_kurus")):
                if o[anahtar] is not None:
                    sayi(wt, r, sut, Decimal(o[anahtar]) / 100, "#,##0.00##")
            sayi(wt, r, 12, o["iade_miktar"], MIKTAR)
            sayi(wt, r, 13, _lira(o["iade_tutar_kurus"]), PARA_BICIMI)
            sayi(wt, r, 14, o["alis_miktar"] - o["iade_miktar"], MIKTAR)
            sayi(wt, r, 15, _lira(o["alis_tutar_kurus"] - o["iade_tutar_kurus"]), PARA_BICIMI)
            sayi(wt, r, 16, o["ilk_tarih"], "DD.MM.YYYY"); sayi(wt, r, 17, o["son_tarih"], "DD.MM.YYYY")
            r += 1
        alis = sum(o["alis_tutar_kurus"] for o in o_liste)
        iade = sum(o["iade_tutar_kurus"] for o in o_liste)
        genel_alis += alis
        genel_iade += iade
        for c in range(1, 18):
            wt.cell(row=r, column=c).fill = ara_dolgu
        _yaz(wt, r, 1, f"{cari_adi} toplamı", kalin=True, doldur="F1F5F9")
        wt.cell(row=r, column=5, value=sum(o["alis_sayisi"] for o in o_liste)).font = Font(bold=True)
        for sut, deger in ((7, alis), (13, iade), (15, alis - iade)):
            sayi(wt, r, sut, _lira(deger), PARA_BICIMI).font = Font(bold=True)
        r += 2
    if satirlar:
        _yaz(wt, r, 1, "GENEL TOPLAM", kalin=True)
        for sut, deger in ((7, genel_alis), (13, genel_iade), (15, genel_alis - genel_iade)):
            sayi(wt, r, sut, _lira(deger), PARA_BICIMI).font = Font(bold=True)
    wt.freeze_panes = "C4"
    for i, g in enumerate([34, 40, 18, 8, 10, 14, 16, 18, 16, 16, 16, 12, 14, 12, 16, 12, 12], start=1):
        wt.column_dimensions[wt.cell(row=1, column=i).column_letter].width = g

    wk = wb.create_sheet("Tüm kalemler")
    basliklar(wk, 1, ["Tarih", "Tedarikçi", "Tür", "Fiş / evrak no", "Tedarikçi evrak no", "Malzeme", "Kategori", "Miktar", "Birim", "Birim fiyat (₺)", "Tutar (₺)"])
    for n, k in enumerate(sorted(satirlar, key=lambda x: metin.katla(x["cari"])), start=2):          # tedarikçiye göre, içinde tarih sırası korunur
        sayi(wk, n, 1, k["tarih"], "DD.MM.YYYY")
        _yaz(wk, n, 2, k["cari"]); _yaz(wk, n, 3, k["tur"]); _yaz(wk, n, 4, k["evrak_no"]); _yaz(wk, n, 5, k["harici_no"])
        _yaz(wk, n, 6, k["malzeme"]); _yaz(wk, n, 7, k["kategori"])
        sayi(wk, n, 8, k["miktar"], MIKTAR); _yaz(wk, n, 9, k["birim"])
        sayi(wk, n, 10, k["fiyat_kurus"] / 100, "#,##0.00##")
        sayi(wk, n, 11, _lira(-k["tutar_kurus"] if k["iade"] else k["tutar_kurus"]), PARA_BICIMI)    # iade eksi görünür
    wk.freeze_panes = "A2"
    wk.auto_filter.ref = f"A1:K{max(len(satirlar) + 1, 2)}"
    for i, g in enumerate([12, 30, 14, 14, 18, 40, 18, 12, 8, 16, 16], start=1):
        wk.column_dimensions[wk.cell(row=1, column=i).column_letter].width = g
    cikti = BytesIO()
    wb.save(cikti)
    return cikti.getvalue()
