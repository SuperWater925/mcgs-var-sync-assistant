"""Synthetic comment snippets, shared by the offline PLC readers."""
import unittest
from xml.etree import ElementTree as ET

from engine.adapters.plc.variable_comments import localized_comment, plcopen_comment, plcopen_comments


class VariableCommentsTests(unittest.TestCase):
    def test_locale_order_and_original_keys(self):
        choices = {"es": " primero ", "en-GB": "Volume", "de_DE": " Menge\r\nGesamt ", "zh": "数量"}
        value, locales = localized_comment(choices, ["de-DE", "en", "zh"])
        self.assertEqual((value, locales["de_DE"]), ("Menge\nGesamt", "Menge\nGesamt"))
        self.assertEqual(list(locales), list(choices))
        self.assertEqual(localized_comment(choices, "ja-JP ; en , zh")[0], "Volume")
        self.assertEqual(localized_comment(choices, ["fr"])[0], "primero")
        self.assertEqual(localized_comment(choices)[0], "数量")
        self.assertEqual(choices["es"], " primero ")

    def test_preferred_exact_regional_fallback_and_extension_language_inheritance(self):
        values = {"en-GB": "regional", "en": "neutral", "fr": "français"}
        self.assertEqual(localized_comment(values, "en | fr")[0], "neutral")
        self.assertEqual(localized_comment(values, "en-US；fr")[0], "français")
        self.assertEqual(localized_comment(values, "en-US")[0], "neutral")
        node = ET.fromstring("""<variable><documentation/><addData xml:lang="en">
            <data><Comment>Start</Comment></data>
            <data CultureName="fr-FR"><Attribute name="urn:vendor:Comment" Value="Marche"/></data>
            <data><StructElement><Description>Other symbol</Description></StructElement></data>
            </addData></variable>""")
        self.assertEqual(plcopen_comments(node, ["fr"]), ("Marche", {"en": "Start", "fr-FR": "Marche"}))
        node = ET.fromstring('<variable><Comments><Comment LanguageCode="it">Avvio</Comment></Comments></variable>')
        self.assertEqual(plcopen_comments(node), ("Avvio", {"it": "Avvio"}))

    def test_empty_documents_continue_to_fallback_without_losing_explicit_clear(self):
        cases = [
            ("<x/>", None),
            ("<x><documentation>  </documentation></x>", ""),
            ('<x comment=""><documentation/><comment>   </comment></x>', ""),
            ('<x description="From attribute"><documentation/></x>', "From attribute"),
            ("<x><documentation/><comment>Comment</comment></x>", "Comment"),
            ("<x><documentation/><description>Text</description></x>", "Text"),
            ("<x><documentation>Declared</documentation><addData><comment>Extra</comment></addData></x>",
             "Declared"),
            ("<x><addData><data><variable><comment>Child</comment></variable></data></addData></x>", None),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(plcopen_comment(ET.fromstring(source)), expected)

    def test_namespaced_add_data_vendor_attribute_and_value(self):
        for payload in ('<v:Description>Text</v:Description>',
                        '<v:Attributes><v:Attribute Name="Comment" Value="Text"/></v:Attributes>',
                        '<v:Comment value="Text"/>'):
            root = ET.fromstring('<variable xmlns:v="urn:vendor"><documentation/><addData><data>' +
                                 payload + '</data></addData></variable>')
            self.assertEqual(plcopen_comment(root), "Text")
        root = ET.fromstring('<x><addData><data name="urn:vendor/comment">Text</data></addData></x>')
        self.assertEqual(plcopen_comment(root), "Text")

    def test_xml_language_variants_do_not_concatenate_translations(self):
        node = ET.fromstring("""<variable><documentation/><addData><data><Comment>
            <Text lang="fr-FR">Vitesse</Text>
            <Text xml:lang="en">Speed</Text>
            <Text Culture="zh-CN">速度</Text>
            <Text language="ja-JP"/>
            </Comment></data></addData></variable>""")
        self.assertEqual(plcopen_comment(node), "速度")
        selected, values = plcopen_comments(node, ["ja", "en"])
        self.assertEqual(selected, "Speed")
        self.assertEqual(values, {"fr-FR": "Vitesse", "en": "Speed", "zh-CN": "速度", "ja-JP": ""})

    def test_xhtml_paragraphs_and_inline_spans_preserve_language_groups(self):
        node = ET.fromstring("""<x xmlns:h="urn:xhtml"><documentation>
          <h:p xml:lang="de">Lauf<h:b>zeit</h:b><h:br/>Neu</h:p>
          <h:p xml:lang="zh">运行时间</h:p>
          <h:p xml:lang="de">Wert</h:p></documentation></x>""")
        self.assertEqual(plcopen_comment(node, "de"), "Laufzeit\nNeu\nWert")
        self.assertEqual(plcopen_comment(node), "运行时间")


if __name__ == "__main__":
    unittest.main()
