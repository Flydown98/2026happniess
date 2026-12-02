import io
import re
import unicodedata
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

HEADERS = ("이름", "휴대전화 번호")
MAX_UPLOAD = 2 * 1024 * 1024
MAX_ROWS = 2000


def participant(name, phone):
    name = unicodedata.normalize("NFC", name.strip()) if isinstance(name, str) else ""
    if type(phone) is int and 1000000000 <= phone <= 1099999999:
        phone = f"0{phone}"
    phone = re.sub(r"[ -]", "", phone) if isinstance(phone, str) else ""
    if not 0 < len(name) <= 50 or not re.fullmatch(r"010[0-9]{8}", phone):
        raise ValueError("이름과 올바른 휴대전화 번호를 입력해 주세요.")
    return name, phone


def read_roster(data):
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("2MB 이하의 .xlsx 파일을 올려 주세요.")
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 256 or sum(entry.file_size for entry in entries) > 12 * 1024 * 1024:
                raise ValueError("엑셀 파일이 너무 큽니다. 양식의 두 열만 남겨 다시 저장해 주세요.")
        workbook = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
        try:
            sheet = workbook.active
            sheet.reset_dimensions()
            rows = sheet.iter_rows(min_col=1, max_col=2)
            header = next(rows, ())
            if tuple(str(cell.value or "").strip() for cell in header) != HEADERS:
                raise ValueError("첫 행에 ‘이름’, ‘휴대전화 번호’ 열이 필요합니다. 엑셀 양식을 사용해 주세요.")
            participants = []
            seen = set()
            duplicates = 0
            for number, (name, phone) in enumerate(rows, 2):
                if number > MAX_ROWS + 1:
                    raise ValueError(f"파일 한 개에 최대 {MAX_ROWS}명까지 등록할 수 있습니다.")
                if name.value is None and phone.value is None:
                    continue
                try:
                    if "f" in (name.data_type, phone.data_type):
                        raise ValueError
                    entry = participant(name.value, phone.value)
                except ValueError:
                    raise ValueError(f"엑셀 {number}행의 이름 또는 휴대전화 번호를 확인해 주세요.") from None
                if entry in seen:
                    duplicates += 1
                    continue
                seen.add(entry)
                participants.append(entry)
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError) as error:
        raise ValueError("올바른 .xlsx 파일을 올려 주세요.") from error
    if not participants:
        raise ValueError("등록할 참가자 정보가 없습니다.")
    return participants, duplicates


def roster_template():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "참가자 명단"
    sheet.append(HEADERS)
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 26
    sheet.column_dimensions["B"].number_format = "@"
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()
