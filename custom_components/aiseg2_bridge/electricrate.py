import re
import requests
from bs4 import BeautifulSoup

url = "http://192.168.1.216/page/setting/initial/71112"  # 固定URL
html = requests.get(url, timeout=10).text
soup = BeautifulSoup(html, "html.parser")

prices = {}   # {"平日": {1: "24.18", 2: "40.46"}, "土日": {1: "24.18"}}

for tr in soup.select("#table_wrapper5_2 tr.row_data"):
    label = tr.select_one("td.text_center").get_text(strip=True)  # 平日 / 土日
    prices[label] = {}
    for icon in tr.select("td.info_tanka_wrapper span.icolor"):
        for c in icon.get("class", []):
            m = re.fullmatch(r"ic_tanka(\d+)", c)
            if m:
                istring = icon.find_next_sibling("span", class_="istring")
                if istring:
                    num = re.search(r"[\d.]+", istring.get_text())
                    prices[label][int(m.group(1))] = float(num.group())

hours = []   # 長さ24、hours[h] が h時台の単価番号
for span in tr.select("div.time_img_wrapper span.tcolor"):
    for c in span.get("class", []):
        m = re.fullmatch(r"ic_tanka(\d+)", c)
        if m:
            hours.append(int(m.group(1)))