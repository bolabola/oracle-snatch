[中文](README.md) | [繁體中文](README.zh-TW.md) | [English](README.en.md) | [日本語](README.ja.md) | **한국어**

# oracle-snatch

![GitHub stars](https://img.shields.io/github/stars/lucasforster1108-boop/oracle-snatch) ![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

Oracle Cloud 공식 API에 무료 ARM 인스턴스(VM.Standard.A1.Flex) 신청을 반복해서 보내다가, 재고가 풀리는 순간 API가 승인할 때까지 버티는 작은 Python 루프 스크립트입니다.

## 왜 만들었나

인기 리전에서는 A1.Flex 용량이 자주 부족합니다. 스크립트는 OCI API로 용량을 주기적으로 확인합니다.

2026년 10월, 저는 이 루프의 초기 버전을 도쿄 리전에서 며칠 동안 돌렸습니다. 로그는 온통 "재고 없음"이었고, 간격을 너무 좁혔다가 429 속도 제한도 몇 번 맞았습니다. 그래도 결국 4코어 / 24GB 머신을 잡았습니다. 지금 셀프호스팅하는 서비스 대부분이 그 위에서 돌고 있고, 요금은 오늘까지도 0입니다. 이 저장소는 그 루프를 정리하고 설정을 전부 파일로 빼낸 버전입니다.

이후 이 이야기를 X에 올렸더니 조회수 31,885회, 북마크 470개를 받았습니다. "재고 없음"에 시달리는 사람이 저만이 아니었던 겁니다.

## 무엇을 하나

- Oracle 공식 API(Python `oci` SDK)만 사용합니다. 콘솔 자동 조작이나 브라우저 흉내는 하지 않습니다.
- 리전 안의 모든 가용성 도메인(AD)을 순회하며 라운드마다 AD당 한 번씩 시도합니다. 도쿄는 AD가 하나뿐이지만, AD가 많은 리전일수록 당첨 확률이 좋습니다.
- "재고 없음"은 "아직 때가 아님"으로 취급합니다. 잠깐 쉬고 다음 AD, 다음 라운드로 넘어갑니다.
- 429를 만나면 길게 백오프합니다(기본 300초). 속도 제한을 뚫고 밀어붙이면 제한만 더 오래갑니다.
- OCI가 서비스 한도 또는 할당량 오류를 반환하면 중지합니다.
- OCI가 생성 요청을 수락하면 OCID를 `snatched.json`에 저장하고 Bark 알림을 보냅니다. 공인 IP는 이후 OCI 콘솔에서 확인할 수 있습니다.
- `BARK_DEVICE_KEY`를 설정하면 알림이 활성화됩니다. IPv6 서브넷에서는 `ASSIGN_IPV6_IP`를 사용할 수 있습니다.
- `--dry-run`은 설정, 이미지와 현재 할당을 확인합니다.

하지 않는 것: 계정 가입, VCN 생성, API 키 발급은 해주지 않고, 없는 재고를 만들어내지도 못합니다. 그저 지치지 않고 대신 물어봐 줄 뿐입니다.

## 설치와 사용법

Oracle Cloud 계정과 API 키가 설정된 OCI 설정 파일(`~/.oci/config`)이 필요합니다. OCI CLI나 SDK를 써본 사람이라면 이미 있는 파일입니다.

서브넷 OCID도 필요합니다. 콘솔에서 Networking -> Virtual Cloud Networks -> 해당 VCN -> Subnets에서 확인합니다. 공인 IP가 필요하면(필요할 겁니다) 퍼블릭 서브넷을 고르세요.

```bash
git clone https://github.com/bolabola/oracle-snatch.git
cd oracle-snatch
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp config.example.env config.env
# config.env에 SUBNET_ID, SSH_PUBLIC_KEY_FILE, BARK_DEVICE_KEY를 설정
python3 snatch.py --dry-run
python3 snatch.py
```

## 장기간 돌리기

- 전용 계정, systemd와 상태 복구는 [영문 안내](README.en.md)를 참고하세요.

## 직접 겪은 함정

- 합계 한도는 `A1_PLAN=payg`에서 4 OCPU / 24 GB, `A1_PLAN=free`에서 2 OCPU / 12 GB입니다. 생성 전에 이달의 계량된 사용량을 읽고 월말까지의 A1 사용량을 예측합니다.
- 부트 볼륨도 무료 블록 스토리지 합계 200GB에 포함됩니다. 작은 서버는 50GB면 충분합니다. "어차피 무료니까"라며 200을 다 채우지 말고, 나머지는 두 번째 머신에 남겨두는 게 이득입니다.
- 재고는 비정기적으로 풀리고, 한밤중도 많습니다. 루프의 의미가 여기 있습니다. 새벽 4시에 깨어 있는 건 스크립트면 되지, 당신이 아니어도 됩니다.
- 재시도 간격을 몇 초로 줄이지 마세요. 더 빨리 잡히지 않고, 429만 먹고 한동안 아무것도 못 잡습니다.

## 파일

- `snatch.py`: 로직 전부, 파일 하나
- `config.example.env`: 모든 설정 항목, 주석 포함
- `oracle-snatch.service`: systemd 서비스 예시

## 라이선스

MIT
