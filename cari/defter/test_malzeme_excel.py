"""Fiş kalemlerinin Excel dökümü: özet + tüm kalemler, süzgeçler, iade, yetki."""
from datetime import date
from decimal import Decimal
from io import BytesIO

import openpyxl
from django.test import TestCase
from django.urls import reverse

from . import malzeme_servisi as ms
from .models import Belge, BelgeKalem, Cari, Malzeme, MalzemeKategori
from .test_yardimci import rol_kullanici


class Temel(TestCase):
    def setUp(self):
        self.a = Cari.objects.create(unvan="ERÖZ HIRDAVAT")
        self.b = Cari.objects.create(unvan="BAŞKA TEDARİKÇİ")
        self.kat = MalzemeKategori.objects.create(ad="Vida grubu")
        self.vida = Malzeme.objects.create(ad="Vida 4x40", kategori=self.kat, birim="ADET")
        self.pense = Malzeme.objects.create(ad="Pense", birim="ADET")

    def fis(self, cari, tur, tarih, kalemler, **kw):
        b = Belge.objects.create(cari=cari, tur=tur, tarih=tarih, tutar_kurus=sum(k[3] for k in kalemler), **kw)
        for i, (m, miktar, fiyat, tutar) in enumerate(kalemler, start=1):
            BelgeKalem.objects.create(belge=b, malzeme=m, sira=i, aciklama=m.ad if m else "serbest", miktar=Decimal(miktar), birim="ADET",
                                      birim_fiyat=Decimal(fiyat), tutar_kurus=tutar)
        return b

    def veri(self):
        self.fis(self.a, "ALIS_FISI", date(2026, 3, 1), [(self.vida, "100", "2.00", 20000), (self.pense, "2", "150.00", 30000)], evrak_no="1")
        self.fis(self.a, "ALIS_FATURASI", date(2026, 4, 1), [(self.vida, "50", "2.50", 12500)], evrak_no="2")
        self.fis(self.b, "ALIS_FISI", date(2026, 4, 5), [(self.vida, "10", "3.00", 3000)], evrak_no="3")
        self.fis(self.a, "IADE", date(2026, 4, 10), [(self.vida, "20", "2.00", 4000)], evrak_no="4")
        iptal = self.fis(self.a, "ALIS_FISI", date(2026, 4, 11), [(self.vida, "999", "9.00", 899100)], evrak_no="5")
        Belge.objects.filter(pk=iptal.pk).update(iptal=True, iptal_nedeni="x")
        Belge.objects.create(cari=self.a, tur="ODEME", tarih=date(2026, 4, 12), tutar_kurus=1000)      # ödemede kalem olmaz; listeye girmez


class ServisTests(Temel):
    def test_dokum_iptal_ve_odeme_haric_eskiden_yeniye(self):
        self.veri()
        s = ms.kalem_dokumu()
        self.assertEqual(len(s), 5)
        self.assertEqual([r["tarih"] for r in s], sorted(r["tarih"] for r in s))
        self.assertNotIn(Decimal(999), [r["miktar"] for r in s])

    def test_ozet_toplamlar_fiyatlar_ve_net(self):
        self.veri()
        o = {x["malzeme"]: x for x in ms.malzeme_ozeti(ms.kalem_dokumu())}
        v = o["Vida 4x40"]
        self.assertEqual((v["alis_miktar"], v["alis_tutar_kurus"], v["alis_sayisi"]), (Decimal(160), 35500, 3))
        self.assertEqual((v["iade_miktar"], v["iade_tutar_kurus"]), (Decimal(20), 4000))
        self.assertEqual((v["son_fiyat_kurus"], v["en_dusuk_kurus"], v["en_yuksek_kurus"]), (Decimal(300), Decimal(200), Decimal(300)))
        self.assertEqual(v["ort_fiyat_kurus"], (Decimal(35500) / 160).quantize(Decimal("0.0001")))
        self.assertEqual(v["tedarikciler"], "BAŞKA TEDARİKÇİ, ERÖZ HIRDAVAT")
        self.assertEqual((v["ilk_tarih"], v["son_tarih"]), (date(2026, 3, 1), date(2026, 4, 10)))

    def test_suzgecler(self):
        self.veri()
        self.assertEqual({r["cari"] for r in ms.kalem_dokumu(self.a)}, {"ERÖZ HIRDAVAT"})
        self.assertEqual(len(ms.kalem_dokumu(bas=date(2026, 4, 1), bit=date(2026, 4, 5))), 2)
        self.assertEqual({r["malzeme"] for r in ms.kalem_dokumu(kategori=self.kat.pk)}, {"Vida 4x40"})
        self.assertEqual({r["malzeme"] for r in ms.kalem_dokumu(kategori="yok")}, {"Pense"})


class ExcelTests(Temel):
    def get(self, **q):
        r = self.client.get(reverse("malzeme_excel"), q)
        self.assertEqual(r.status_code, 200)
        return openpyxl.load_workbook(BytesIO(r.content)), r

    def setUp(self):
        super().setUp()
        self.client.force_login(rol_kullanici("m", "Muhasebe"))
        self.veri()

    def test_iki_sayfa_ve_degerler(self):
        wb, r = self.get(cari=self.a.pk)
        self.assertIn("spreadsheetml", r["Content-Type"])
        self.assertRegex(r["Content-Disposition"], r'filename="malzeme_listesi_eroz_hirdavat_\d{8}\.xlsx"')
        self.assertEqual(wb.sheetnames, ["Tedarikçiye göre", "Malzeme özeti", "Tüm kalemler"])
        ozet = {row[0].value: row for row in wb["Malzeme özeti"].iter_rows(min_row=4) if row[0].value and row[0].value != "TOPLAM"}
        v = ozet["Vida 4x40"]                                   # satır hücreleri 0 tabanlı: A=0
        self.assertEqual(v[3].value, 2)                         # ERÖZ'den 2 alış
        self.assertAlmostEqual(float(v[4].value), 150.0)        # 100 + 50 adet
        self.assertAlmostEqual(float(v[5].value), 325.0)        # 200,00 + 125,00
        self.assertAlmostEqual(float(v[12].value), 130.0)       # net miktar: 150 - 20 (iade)
        self.assertAlmostEqual(float(v[13].value), 285.0)       # net tutar: 325 - 40 (iade)
        self.assertNotIn("BAŞKA", str(v[16].value))             # diğer tedarikçi karışmadı

    def test_tedarikciye_gore_sayfasi_gruplu_ve_toplamli(self):
        wb, _ = self.get()
        ws = wb["Tedarikçiye göre"]
        satirlar = [[c.value for c in row] for row in ws.iter_rows(min_row=4)]
        def bul(ad): return [r for r in satirlar if r[0] == ad]
        # BAŞKA TEDARİKÇİ önce (Türkçe sıra: B < E): yalnızca kendi malzemesi
        ilk = next(r for r in satirlar if r[0])
        self.assertEqual(ilk[0], "BAŞKA TEDARİKÇİ")
        b = [r for r in satirlar if r[0] == "BAŞKA TEDARİKÇİ" and r[1]]
        self.assertEqual([(r[1], float(r[5])) for r in b], [("Vida 4x40", 10.0)])
        e = {r[1]: r for r in satirlar if r[0] == "ERÖZ HIRDAVAT" and r[1]}
        self.assertEqual(set(e), {"Vida 4x40", "Pense"})
        self.assertAlmostEqual(float(e["Vida 4x40"][6]), 325.0)                          # ERÖZ'ün vidası: 200 + 125
        self.assertAlmostEqual(float(e["Vida 4x40"][14]), 285.0)                         # net (iade düşülmüş)
        ara = next(r for r in satirlar if r[0] == "ERÖZ HIRDAVAT toplamı")
        self.assertAlmostEqual(float(ara[6]), 325.0 + 300.0)                              # vida + pense alış
        self.assertAlmostEqual(float(ara[14]), 325.0 + 300.0 - 40.0)
        genel = next(r for r in satirlar if r[0] == "GENEL TOPLAM")
        self.assertAlmostEqual(float(genel[6]), 325.0 + 300.0 + 30.0)

    def test_tum_kalemler_tedarikciye_gore_sirali(self):
        wb, _ = self.get()
        adlar = [r[1] for r in wb["Tüm kalemler"].iter_rows(min_row=2, values_only=True)]
        self.assertEqual(adlar, sorted(adlar, key=lambda a: a.replace("İ", "i").lower()))

    def test_tum_kalemlerde_iade_eksi_ve_sayilar_gercek_sayi(self):
        wb, _ = self.get()
        ws = wb["Tüm kalemler"]
        satirlar = list(ws.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(satirlar), 5)
        iade = next(s for s in satirlar if s[2] == "İade")
        self.assertAlmostEqual(float(iade[10]), -40.0)
        for s in satirlar:
            self.assertIsInstance(s[0], (date, __import__("datetime").datetime))
            self.assertNotIsInstance(s[7], str)
            self.assertNotIsInstance(s[10], str)

    def test_suzgec_parametreleri_iki_tarih_bicimi(self):
        wb, _ = self.get(bas="01.04.2026", bit="05.04.2026")
        self.assertEqual(wb["Tüm kalemler"].max_row, 3)
        wb, _ = self.get(bas="2026-04-01", bit="2026-04-05", kategori=self.kat.pk)
        self.assertEqual(wb["Tüm kalemler"].max_row, 3)
        wb, _ = self.get(bas="2026-04-05", bit="2026-04-01")                              # ters aralık yer değiştirir
        self.assertEqual(wb["Tüm kalemler"].max_row, 3)

    def test_bozuk_parametreler_cokmez(self):
        for q in ({"cari": "abc"}, {"cari": "99999"}, {"bas": "x", "bit": "y"}, {"kategori": "zzz"}, {"bas": "1900-01-01"}):
            self.get(**q)

    def test_formul_enjeksiyonu_olmaz(self):
        m = Malzeme.objects.create(ad='=HYPERLINK("http://x")')
        self.fis(self.a, "ALIS_FISI", date(2026, 5, 1), [(m, "1", "1.00", 100)], evrak_no="9")
        wb, _ = self.get()
        for ws in wb:
            for row in ws.iter_rows():
                for c in row:
                    self.assertNotEqual(c.data_type, "f", f"{ws.title}!{c.coordinate}")

    def test_kalemsiz_veri_de_dosya_verir(self):
        Belge.objects.all().delete()
        wb, _ = self.get()
        self.assertEqual(wb["Tüm kalemler"].max_row, 1)                                  # yalnızca başlık satırı


class EkranVeYetkiTests(Temel):
    def test_yetki(self):
        self.assertEqual(self.client.get(reverse("malzeme_excel")).status_code, 302)
        self.client.force_login(rol_kullanici("rolsuz"))
        self.assertNotEqual(self.client.get(reverse("malzeme_excel")).status_code, 200)
        for rol, beklenen in (("Görüntüleyici", 200), ("Muhasebe", 200), ("Kasiyer", 403)):
            self.client.force_login(rol_kullanici("u" + rol[:3], rol))
            self.assertEqual(self.client.get(reverse("malzeme_excel")).status_code, beklenen, rol)

    def test_ekstre_ve_malzemeler_sayfasinda_baglanti(self):
        self.client.force_login(rol_kullanici("m", "Muhasebe"))
        r = self.client.get(reverse("cari_ekstre", args=[self.a.pk]), {"bas": "01.03.2026", "bit": "31.03.2026"})
        self.assertContains(r, f"{reverse('malzeme_excel')}?cari={self.a.pk}&bas=01.03.2026&bit=31.03.2026")
        r = self.client.get(reverse("malzemeler"))
        self.assertContains(r, "Excel'e aktar")
        self.assertContains(r, 'name="cari"')
        self.assertContains(r, "BAŞKA TEDARİKÇİ")
