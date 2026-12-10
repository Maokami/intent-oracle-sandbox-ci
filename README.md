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


## 양 판본 PR 재생 (`replay-pr-pair.yml`)

`manifests/pr_replay_v4.json`의 공개 PR 30건(공개 메타데이터만, 정답 라벨 없음)을 base(merge-base)와 head 양 판본으로 재생한다. `workflow_dispatch` 입력 `split`은 `dev`, `eval_python`, `eval_cpp`, `all` 중 하나이며 matrix는 `fail-fast: false`, `max-parallel: 6`이다.

1. 호스트 준비(`replay/prepare.py`): git plumbing(`core.hooksPath=/dev/null`)과 GitHub API 읽기만 한다. merge-base 계산, API diff SHA-256과 manifest 값 대조, 변경 경로 대조, 트리 export, 회귀 후보의 후속 PR에서 테스트 파일만 추출해 판본별 `witness_tests/`를 만든다. 대상 저장소 코드는 실행하지 않는다.
2. 휠 준비(`replay/fetch_wheels.py`): 소스를 마운트하지 않은 신뢰 이미지에서 `--only-binary :all:` 휠만 받는다(`--exclude-newer`로 PR 시점 근처 해상도). sdist 빌드 훅은 실행되지 않는다.
3. 격리 실행(`replay/run_isolated.sh` → `replay/sandbox_runner.py`): 판본마다 새 컨테이너에서 `--network=none --read-only --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --pids-limit 128 --memory 4g --memory-swap 4g --cpus 2 --ulimit cpu=120:120`, 크기 제한 tmpfs(`/work`만 빌드 산출물 실행을 위해 `exec`, `/tmp`는 `noexec`, 모두 `nosuid,nodev`), 주소공간 4 GiB(`prlimit`), `env -i` 환경, wall timeout으로 빌드·관련 기존 테스트·witness 테스트를 실행한다. 소스·witness·휠·plan은 모두 read-only 마운트다. 컨테이너 안에서 네트워크·권한·환경 격리를 다시 확인해 결과에 남긴다.
4. 수집(`replay/collect.py`): 64 KiB 이하 `result_<id>.json`과 상태(`verified_regression`, `verified_clean_buildable`, `needs_manual_witness`, `build_failed`, `timeout`, `existing_tests_failed`)를 아티팩트로 올린다.

witness 테스트는 채점자 전용 자산이며 리뷰 대상 모델에 전달하지 않는다.
