import io
from itertools import combinations
import re
import unicodedata
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.utils.exceptions import InvalidFileException

# XML 1.0 cannot represent these characters in worksheet cells.
INVALID_CELL_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
LEGACY_HEADERS = ("이름", "휴대전화 번호")
HEADERS = (*LEGACY_HEADERS, "구분", "도시락 수령 대상")
LINK_HEADERS = (*HEADERS, "참석 형태", "동반 이용인 이름", "동반 이용인 휴대전화")
COMPANION_HEADERS = (*LINK_HEADERS, "동반 이용인 도시락 대상")
UNLINKED_COMPANION = -1
CATEGORIES = ("활동지원사", "맞춤형지원사", "근로지원인", "복지관 이용인", "기타")
STAFF_ROLES = CATEGORIES[:3]
STAFF_GROUPS = tuple(" / ".join(group) for size in (1, 2, 3) for group in combinations(STAFF_ROLES, size))
CATEGORY_OPTIONS = STAFF_GROUPS + CATEGORIES[3:]


def affiliation(value):
    if not isinstance(value, str):
        return ""
    roles = {role.strip() for role in re.split(r"[/,·+]", value)}
    if roles <= set(STAFF_ROLES):
        return " / ".join(role for role in STAFF_ROLES if role in roles)
    if value.strip() in CATEGORIES[3:]:
        return value.strip()
    return ""


MEAL_OPTIONS = {"대상": True, "미대상": False}
MAX_UPLOAD = 2 * 1024 * 1024
MAX_ROWS = 2000


def participant(name, phone, *, phone_optional=False):
    name = unicodedata.normalize("NFC", name.strip()) if isinstance(name, str) else ""
    if INVALID_CELL_TEXT.search(name):
        raise ValueError("이름에 표시할 수 없는 문자가 있습니다. 이름을 다시 입력해 주세요.")
    if not 0 < len(name) <= 50:
        raise ValueError("참가자 이름을 1~50자로 입력해 주세요.")
    if phone_optional and (phone is None or isinstance(phone, str) and not phone.strip()):
        return name, ""
    if type(phone) is int and 1000000000 <= phone <= 1099999999:
        phone = f"0{phone}"
    phone = re.sub(r"[ -]", "", phone) if isinstance(phone, str) else ""
    if not re.fullmatch(r"010[0-9]{8}", phone):
        raise ValueError("이름과 올바른 휴대전화 번호를 입력해 주세요.")
    return name, phone


def participant_options(category, meal):
    category = affiliation(category)
    meal = meal.strip() if isinstance(meal, str) else ""
    if not category:
        raise ValueError("소속을 선택하세요. 활동지원사·맞춤형지원사·근로지원인은 함께 선택할 수 있습니다.")
    if meal not in MEAL_OPTIONS:
        raise ValueError("참가자 구분과 도시락 수령 대상을 선택해 주세요.")
    return category, MEAL_OPTIONS[meal]


def read_roster(data):
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("2MB 이하의 .xlsx 파일을 올려 주세요.")
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 256 or sum(entry.file_size for entry in entries) > 12 * 1024 * 1024:
                raise ValueError("엑셀 파일이 너무 큽니다. 양식에 있는 열만 남겨 다시 저장해 주세요.")
        workbook = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
        try:
            sheet = workbook.active
            sheet.reset_dimensions()
            rows = sheet.iter_rows(min_col=1, max_col=8)
            header = next(rows, ())
            actual = tuple(str(cell.value or "").strip() for cell in header)
            legacy = actual == (*LEGACY_HEADERS, "", "", "", "", "", "")
            if not legacy and actual not in ((*HEADERS, "", "", "", ""), (*LINK_HEADERS, ""), COMPANION_HEADERS):
                raise ValueError("엑셀 첫 행의 제목이 양식과 다릅니다. 관리자 화면에서 양식을 내려받아 주세요.")
            participants = []
            seen = {}
            duplicates = 0
            for number, cells in enumerate(rows, 2):
                if number > MAX_ROWS + 1:
                    raise ValueError(f"파일 한 개에 최대 {MAX_ROWS}명까지 등록할 수 있습니다.")
                if all(cell.value is None for cell in cells):
                    continue
                name, phone, category, meal, mode, guest, number_cell, guest_meal = cells
                try:
                    if any(cell.data_type == "f" for cell in cells):
                        raise ValueError("수식 대신 값을 입력해 주세요.")
                    identity = participant(name.value, phone.value, phone_optional=True)
                    options = (None, True) if legacy else participant_options(category.value, meal.value)
                    link = ()
                    if any(c.value is not None for c in cells[4:]):
                        if actual not in ((*LINK_HEADERS, ""), COMPANION_HEADERS):
                            raise ValueError("동반자 설정은 새 양식의 참가자 행에 입력해 주세요.")
                        if guest_meal.value is not None and (actual != COMPANION_HEADERS or guest.value is None or guest_meal.value not in MEAL_OPTIONS):
                            raise ValueError("동반 이용인의 이름·번호와 도시락 대상 또는 미대상을 입력하세요.")
                        if mode.value == "동반" and guest.value is None and number_cell.value is None:
                            link = ("동반",)
                        elif mode.value in (None, "동반") and (guest.value is not None or number_cell.value is not None):
                            if guest.value is None:
                                raise ValueError("동반 이용인 이름과 휴대전화 번호를 함께 입력하거나 두 칸 모두 비워 주세요.")
                            link = ("동반", *participant(guest.value, number_cell.value, phone_optional=True))
                            if guest_meal.value is not None:
                                link += (MEAL_OPTIONS[guest_meal.value],)
                        elif mode.value == "단독" and guest.value is None and number_cell.value is None:
                            link = ("단독",)
                        else:
                            raise ValueError("참석 형태는 단독 또는 동반으로 입력하세요. 단독이면 동반 이용인 두 칸을 비워 주세요.")
                except ValueError as error:
                    raise ValueError(f"엑셀 {number}행: {error}") from None
                if identity in seen:
                    index = seen[identity]
                    previous = participants[index]
                    if identity[1] and previous[2] in STAFF_GROUPS and options[0] in STAFF_GROUPS:
                        if previous[3] != options[1] or (previous[4:] and link and previous[4:] != link):
                            raise ValueError(f"엑셀 {number}행: 같은 참가자의 도시락 또는 동반 정보가 다릅니다. 확인 후 다시 등록하세요.")
                        merged = affiliation(previous[2] + "/" + options[0])
                        participants[index] = (*identity, merged, options[1], *(previous[4:] or link))
                    elif not identity[1] and previous[2] != options[0]:
                        raise ValueError(f"엑셀 {number}행: 번호 없는 동명이인은 구분할 수 없습니다. 같은 분이면 한 행에 소속을 모두 선택하세요.")
                    duplicates += 1
                    continue
                seen[identity] = len(participants)
                participants.append((*identity, *options, *link))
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
    sheet.append(COMPANION_HEADERS)
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 26
    sheet.column_dimensions["B"].number_format = "@"
    sheet.column_dimensions["C"].width = 46
    sheet.column_dimensions["D"].width = 22
    for column in "EFGH":
        sheet.column_dimensions[column].width = 24
    sheet.column_dimensions["G"].number_format = "@"
    mode_help = "모든 참가자 구분에서 단독 또는 동반을 선택할 수 있습니다. 동반자 정보 없이 동반만 선택해도 됩니다."
    link_help = "이름과 휴대전화 번호를 함께 입력하면 자동 연결됩니다. 번호가 없는 새 이용인은 G열을 비우고 H열에서 도시락 대상 여부를 선택하세요."
    sheet["B1"].comment = Comment("번호가 없으면 비워 두세요. 명단에 등록되며 알림톡 발송 대상에서 제외됩니다.", "참가자 관리")
    sheet["E1"].comment = Comment(mode_help, "참가자 관리")
    for column in ("F1", "G1"):
        sheet[column].comment = Comment(link_help, "참가자 관리")
    for column, options in (("C", CATEGORY_OPTIONS), ("D", MEAL_OPTIONS), ("E", ("단독", "동반")), ("H", MEAL_OPTIONS)):
        validation = DataValidation(type="list", formula1='"' + ",".join(options) + '"', showErrorMessage=True)
        if column == "C":
            validation.showInputMessage = True
            validation.promptTitle = "소속 선택"
            validation.prompt = "여러 소속은 조합을 선택하세요. 이름과 전화번호가 같으면 여러 행의 지원사·지원인 소속을 합칩니다."
        if column == "E":
            validation.showInputMessage = True
            validation.promptTitle = "참석 형태 선택"
            validation.prompt = mode_help
        validation.errorTitle = "값 확인"
        validation.error = "목록에 있는 항목을 선택해 주세요."
        sheet.add_data_validation(validation)
        validation.add(f"{column}2:{column}{MAX_ROWS + 1}")
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def attendance_status(row):
    if row["canceled_at"]:
        return "참여 취소"
    return "참석" if row["arrived_at"] else "미참석"


def roster_report(rows, now):
    from datetime import datetime, timezone
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    def local_time(value):
        if value:
            utc = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
            return utc.astimezone(now.tzinfo).replace(tzinfo=None)

    workbook = Workbook()
    summary = workbook.active
    summary.title = "접수 현황"
    sheet = workbook.create_sheet("전체 명단")
    sheet.append(("이름", "휴대전화 번호", "구분", "명단 등록 시각", "참석 상태", "현장 참석 확인 시각",
                  "도시락 대상", "도시락 수령", "도시락 수령 시각", "참여 취소 시각", "참가권 번호", "참석 형태", "동반 이용인 이름", "동반 이용인 휴대전화"))
    by_id = {row["id"]: row for row in rows}
    counts = dict.fromkeys(("참석", "미참석", "참여 취소"), 0)
    for number, row in enumerate(rows, 2):
        state = attendance_status(row)
        counts[state] += 1
        guest = by_id.get(row["companion_id"])
        mode = "동반" if guest or row["companion_id"] == UNLINKED_COMPANION else "단독" if row["companion_id"] == 0 else None
        sheet.append((INVALID_CELL_TEXT.sub("", row["name"]), row["phone"], row["category"] or "미분류", local_time(row["created_at"]),
                      state, local_time(row["arrived_at"]), "대상" if row["meal_eligible"] else "미대상",
                      "수령" if row["meal_at"] else ("미수령" if row["meal_eligible"] else "미대상"),
                      local_time(row["meal_at"]), local_time(row["canceled_at"]), row["ticket"], mode,
                      INVALID_CELL_TEXT.sub("", guest["name"]) if guest else None, guest["phone"] if guest else None))
        if guest:
            sheet.cell(number, 13).data_type = "s"
        sheet.cell(number, 1).data_type = "s"
    summary.append(("집계 항목", "결과"))
    summary.append(("다운로드 시각 (한국시간)", now.replace(tzinfo=None)))
    summary.append(("전체 등록 인원 (참여 취소 포함)", len(rows)))
    for label, count in counts.items():
        summary.append((label, count))
    summary.append(("도시락 수령 (취소 후에도 수령 기록 포함)", sum(bool(row["meal_at"]) for row in rows)))
    summary.append(("도시락 미수령 (참여 취소 제외)", sum(
        bool(row["meal_eligible"] and not row["meal_at"] and not row["canceled_at"]) for row in rows)))
    sheet.auto_filter.ref = sheet.dimensions
    for page, widths in ((summary, (36, 25)), (sheet, (22, 19, 46, 24, 15, 24, 16, 16, 24, 24, 23, 16, 22, 22))):
        page.freeze_panes = "A2"
        for index, width in enumerate(widths, 1):
            page.column_dimensions[get_column_letter(index)].width = width
            header = page.cell(1, index)
            header.font = Font(bold=True, color="FFFFFF")
            header.fill = PatternFill("solid", fgColor="443078")
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()
