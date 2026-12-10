# 공개 전용 격리 CI 수용 시험

소유자가 공개 게시와 시험 실행을 승인한 후 이 디렉터리의 내용만 빈 공개 저장소의 main 브랜치에 올린다. 아래 명령은 gh와 git 인증이 설정된 pod에서 실행한다.

```sh
draft=<path-to-this-draft-directory>
dest=$(mktemp -d)
cp -R "$draft"/. "$dest"/
cd "$dest"
git init -b main
git add Dockerfile fixture probe_sandbox.py README.md .github
git commit -m 'Add public sandbox acceptance test'
gh repo create Maokami/intent-oracle-sandbox-ci --public --source=. --remote=origin --push
gh workflow run sandbox-acceptance.yml --repo Maokami/intent-oracle-sandbox-ci --ref main
```

Actions에서 방금 요청한 실행을 열어 probe 작업 성공과 sandbox-acceptance 아티팩트의 result.json을 확인한다. status가 accepted이고 모든 checks 값이 true여야 한다. 건너뛴 작업, 시간 초과, 아티팩트 누락은 미합격이다. 이 시험은 저장소에 포함된 fixture만 실행한다. 빌드 단계는 패키지 설치를 위해 네트워크를 사용하며 probe 컨테이너는 외부 네트워크가 차단된다. 이후 시험에는 실행 URL과 이미지 ID를 함께 기록한다.

