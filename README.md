# 2026 행복 참가권 관리

Python 3.12 이상이 필요합니다.

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
read -rsp '관리자 비밀번호: ' ADMIN_PASSWORD
printf '\n'
export ADMIN_PASSWORD
python3 app.py
```

브라우저에서 `http://127.0.0.1:3000/admin`을 엽니다. 관리자는 서버의 `ADMIN_PASSWORD`만 입력해 로그인합니다. 기본 주소는 `127.0.0.1:3000`입니다. 외부에 공개할 때는 HTTPS 리버스 프록시 뒤에 단일 앱 프로세스로 운영하고, 영구 저장소에 `DB_PATH`를 지정하세요. 기본 SQLite 경로는 `data/applications.sqlite3`입니다.

## 솔라피 설정

서버 환경에 다음 값을 설정한 뒤 앱을 재시작합니다.

| 환경 변수 | 값 |
| --- | --- |
| `ADMIN_PASSWORD` | 관리자 전용 비밀번호 |
| `SOLAPI_API_KEY` | 솔라피 API Key |
| `SOLAPI_API_SECRET` | 솔라피 API Secret |
| `SOLAPI_SENDER` | 솔라피에 등록한 발신번호, 하이픈 없이 입력 |
| `SOLAPI_PFID` | 솔라피에 등록한 카카오 채널의 발신 프로필 ID |
| `SOLAPI_TEMPLATE_ID` | 승인된 참가권 알림톡 템플릿 ID |

알림톡 템플릿 본문에 `#{이름}`과 `#{참가권번호}`를 넣고, 웹 링크 버튼 **참가 확인**의 모바일 URL과 PC URL에 공개 주소를 지정합니다.

```text
https://2026happniess-production.up.railway.app/confirm/#{참가토큰}
```

승인된 템플릿 ID를 `SOLAPI_TEMPLATE_ID`에 넣으세요. 실제 발송 전에는 테스트 번호 한 개로 버튼과 참가 완료 기록을 확인합니다. 알림톡(ATA)을 사용하며 SMS 대체 발송은 비활성화됩니다. 서버에서 `api.solapi.com`으로 HTTPS 연결이 가능해야 합니다.

관리자 화면에서 **엑셀 양식 내려받기**를 누른 뒤 첫 시트의 **이름**, **휴대전화 번호** 열에 참가자 정보를 입력합니다. 한 파일에 최대 2,000명과 2MB를 지원합니다. 중복 번호는 제외하고 잘못된 행이 있으면 저장 전에 행 번호를 표시합니다. **일괄 발송**은 아직 발송하지 않은 사람만 영구 대기열에 넣습니다. 브라우저를 닫아도 서버가 처리합니다. 발송 실패는 개별 재시도할 수 있습니다.

알림톡의 개인 링크를 열고 **참가 확인**을 누르면 관리자 화면에서 **참가 완료**와 시각을 확인할 수 있습니다. 알림톡의 수신 성공 여부도 별도 열에 표시됩니다. 이전 버전에서 수신 성공한 사람에게는 관리자 화면에서 확인 링크를 개별 발송할 수 있습니다.

확정된 발송 실패는 관리자 화면에서 재시도할 수 있습니다. 네트워크 시간 초과 등으로 발송 접수 여부가 불명확하면 **발송 결과 확인 필요**를 표시합니다. 중복 발송을 막기 위해 이 경우 솔라피 콘솔에서 발송 내역을 확인하세요.

## 공개 HTTPS 배포

Docker 서비스로 배포할 수 있습니다. 빌드에 저장소 루트의 `Dockerfile`을 사용하고, 호스팅 서비스의 HTTPS 프록시가 앱의 내부 포트 3000으로 연결되도록 설정합니다. 호스팅 서비스가 `PORT`를 지정하면 앱은 해당 포트를 사용합니다. 상태 확인 경로는 `/healthz`입니다.

SQLite 데이터를 보관할 영구 볼륨을 `/app/data`에 마운트합니다. 컨테이너 시작 시 마운트 디렉터리의 소유권을 맞춘 뒤 앱은 UID/GID `10001:10001`로 실행됩니다. 컨테이너를 별도 사용자로 시작하도록 지정했다면 해당 사용자에게 볼륨 쓰기 권한을 사전에 부여하세요. 인스턴스는 한 개로 설정합니다. 호스팅 서비스의 비밀 설정에 `ADMIN_PASSWORD`와 솔라피 설정을 넣습니다. 발급된 HTTPS 주소에서 `/admin`을 열어 로그인합니다.

Docker가 설치된 배포 서버에서 HTTPS 프록시 뒤에 실행하는 예시입니다. `--env-file`에는 서버에서 권한을 제한해 관리하는 환경 변수 파일의 경로를 지정합니다.

```sh
docker build -t happiness-tickets .
docker run -d --name happiness-tickets --restart unless-stopped \
  --env-file /secure/path/happiness.env \
  --mount type=volume,source=happiness-data,target=/app/data \
  -p 127.0.0.1:3000:3000 happiness-tickets
```
