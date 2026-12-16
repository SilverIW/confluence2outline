# Confluence는 내보내기 사전준비 필요
내보내기는 space별로 내보내기 - html 전체 파일로 해서 다운로드 해 두어야 함.

# dry-run
python3 confluence2outline.py Confluence-space-export-015627_html.zip --dry-run out  
cat out/_tree.txt                       # 페이지 계층 확인  
less out/2.Service-Key-Exchange_7045403.md   # 변환된 본문 샘플 확인

# 실제 Migration시는 API키 SET 한 후 
export OUTLINE_API_TOKEN=ol_api_xxxxxxxx      # Outline Settings → API & Apps에서 발급  
python3 confluence2outline.py Confluence-space-export-015627_html.zip \  
  --url https://outline.domain.com --collection "import-test" --state test_state.json

# 병렬 처리로 속도를 빠르게 
python3 confluence2outline.py Confluence-space-export-015627.html.zip \  
  --url https://outline.domain.com --collection "import-parallel" --state test_parallel_state.json \    
  --delay 0.2 --workers 4

# 여러개 SPACE 백그라운드 작업으로 
nohup python3 confluence2outline.py Confluence-space-export-015627_html.zip --url https://outline.domain.com --collection "import1" \  
  --state import1_state.json --workdir work_import1 --delay 0.2 --workers 2 > import1.log 2>&1 &
  
nohup python3 confluence2outline.py Confluence-space-export-115627_html.zip --url https://outline.domain.com --collection "import2" \  
  --state import2_state.json --workdir work_import2 --delay 0.2 --workers 2 > import2.log 2>&1 &
  
tail -f import1.log import2.log
