# venture-experiments

venture-loop 의 실험들을 한 레포에서 운영한다. 실험 하나 = `experiments/<이름>/` 디렉터리 하나.
정식 서비스로 올릴 실험은 그때 디렉터리를 이력째 떼어 레포를 분리한다(사람이 정한다).

```
experiments/<이름>/
  experiment.yaml   name, hypothesis, public
  app/              Dockerfile 과 코드 → ghcr.io/dlddu/venture-experiments/<이름>:<app 트리 해시>
  deploy/           kustomize. Deployment 는 `image: web`, 공개 실험은 Service `web`(포트 80)
```

## 규칙 (scripts/experiments.py)

- PR 하나는 실험 하나만 바꾼다. `experiments/` 밖(플랫폼)을 바꾸면 `review/manual-approval` 이 필요하다.
- 실험 제거(`experiment.yaml` 삭제)도 `review/manual-approval` 이 필요하다. 디렉터리를 지우면 네임스페이스까지 지워지기 때문이다. venture-loop 에이전트는 `experiment.delete` 를 요청하고, 사람이 승인하면 게이트웨이가 삭제 PR 에 승인 상태를 붙여 연다.
- deploy/ 에는 Deployment, Service, ConfigMap, Job, CronJob 만. 네임스페이스·서비스 계정·Secret 을 쓰지 않는다.
- 이 검사는 `protected-paths` 체크가 base(main)의 스크립트로 한다. PR 이 검사 스크립트를 고쳐도 그 PR 에는 적용되지 않는다.

## 플랫폼이 실험마다 만드는 것 (deploy 브랜치의 platform/)

- 네임스페이스 `exp-<이름>`: Pod Security restricted, 리소스 한도, 네트워크 정책(들어오는 건 Traefik 만, 나가는 건 인터넷만 — 클러스터·노드·메타데이터 차단).
- 입장 정책: 실험 파드는 Secret 을 마운트하거나 읽을 수 없고 서비스 계정 토큰도 없다.
- deploy/ 는 그 네임스페이스만 만질 수 있는 서비스 계정으로 Flux 가 적용한다.
- 공개 실험은 `https://<이름>.dlddu.dev` (WAF + 요청 수 제한).
- venture-loop 게이트웨이의 `experiment.pause`(긴급 중단 1단계)는 이 실험의 Flux Kustomization 을 멈추고 Deployment 를 0 으로 줄일 수 있다. 그 밖의 권한은 없다.
- 결제는 venture-loop 게이트웨이의 상품 행동으로 만든다(`experiment` = 이 이름). 정산이 실험별로 나뉜다.

## 배포

main 머지 → `main` 워크플로가 바뀐 실험 이미지를 발행하고 `deploy` 브랜치를 다시 쓴다 → Flux 적용.
디렉터리를 지우면 그 실험의 네임스페이스도 지워진다.
