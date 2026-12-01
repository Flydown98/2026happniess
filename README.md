# 2026 행복 참가권 관리

Python 3.12 이상에서 추가 패키지 설치 없이 실행합니다.

```sh
read -rsp '관리자 비밀번호: ' ADMIN_PASSWORD
printf '\n'
export ADMIN_PASSWORD
python3 app.py
```

브라우저에서 `http://127.0.0.1:3000/admin`을 엽니다. 관리자는 사용자 이름 `admin`과 서버의 `ADMIN_PASSWORD`로 로그인합니다. 기본 주소는 `127.0.0.1:3000`입니다. 외부에 공개할 때는 HTTPS 리버스 프록시 뒤에 단일 앱 프로세스로 운영하고, 영구 저장소에 `DB_PATH`를 지정하세요. 기본 SQLite 경로는 `data/applications.sqlite3`입니다.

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

승인 템플릿은 `#{이름}`, `#{참가권번호}` 변수를 사용해야 합니다. 메시지 유형은 알림톡(ATA)이며 SMS 대체 발송은 비활성화됩니다. 서버에서 `api.solapi.com`으로 HTTPS 연결이 가능해야 합니다. API Secret은 서버가 요청마다 HMAC 서명을 만들 때 사용합니다.

관리자 화면에서 확정 명단의 이름과 휴대전화 번호를 등록합니다. 휴대전화 번호당 한 명을 등록할 수 있습니다. 관리자가 **참가권 발송**을 누르면 서버가 발송 결과를 주기적으로 조회합니다. 솔라피가 알림톡 성공 코드 `4000`을 보고하면 관리자 화면을 새로고침했을 때 **참가 확정**과 확인 시각이 표시됩니다. 카카오톡 메시지 열람 여부는 확인하지 않습니다.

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
