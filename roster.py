import io
import re
import unicodedata
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.utils.exceptions import InvalidFileException

LEGACY_HEADERS = ("이름", "휴대전화 번호")
HEADERS = (*LEGACY_HEADERS, "구분", "도시락 수령 대상")
CATEGORIES = ("활동지원사", "맞춤형지원사", "근로지원인", "복지관 이용인", "기타")
MEAL_OPTIONS = {"대상": True, "미대상": False}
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


def participant_options(category, meal):
    category = category.strip() if isinstance(category, str) else ""
    meal = meal.strip() if isinstance(meal, str) else ""
    if category not in CATEGORIES or meal not in MEAL_OPTIONS:
        raise ValueError("참가자 구분과 도시락 수령 대상을 선택해 주세요.")
    return category, MEAL_OPTIONS[meal]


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
            rows = sheet.iter_rows(min_col=1, max_col=4)
            header = next(rows, ())
            actual = tuple(str(cell.value or "").strip() for cell in header)
            legacy = actual == (*LEGACY_HEADERS, "", "")
            if not legacy and actual != HEADERS:
                raise ValueError("엑셀 첫 행의 제목이 양식과 다릅니다. 관리자 화면에서 양식을 내려받아 주세요.")
            participants = []
            seen = set()
            duplicates = 0
            for number, cells in enumerate(rows, 2):
                if number > MAX_ROWS + 1:
                    raise ValueError(f"파일 한 개에 최대 {MAX_ROWS}명까지 등록할 수 있습니다.")
                if all(cell.value is None for cell in cells):
                    continue
                name, phone, category, meal = cells
                try:
                    if any(cell.data_type == "f" for cell in cells):
                        raise ValueError("수식 대신 값을 입력해 주세요.")
                    identity = participant(name.value, phone.value)
                    options = (None, True) if legacy else participant_options(category.value, meal.value)
                except ValueError as error:
                    raise ValueError(f"엑셀 {number}행: {error}") from None
                if identity in seen:
                    duplicates += 1
                    continue
                seen.add(identity)
                participants.append((*identity, *options))
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError) as error:
        raise ValueError("올바른 .xlsx 파일을 올려 주세요.") from error
    if not participants:
        raise ValueError("등록할 참가자 정보가 없습니다.")
    return participants, duplicates, legacy


def roster_template():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "참가자 명단"
    sheet.append(HEADERS)
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 26
    sheet.column_dimensions["B"].number_format = "@"
    sheet.column_dimensions["C"].width = 22
    sheet.column_dimensions["D"].width = 22
    for column, options in (("C", CATEGORIES), ("D", MEAL_OPTIONS)):
        validation = DataValidation(type="list", formula1='"' + ",".join(options) + '"', showErrorMessage=True)
        validation.errorTitle = "값 확인"
        validation.error = "목록에 있는 항목을 선택해 주세요."
        sheet.add_data_validation(validation)
        validation.add(f"{column}2:{column}{MAX_ROWS + 1}")
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()
