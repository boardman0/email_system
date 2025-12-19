# Deployment Procedure

> The default account has `sudo` privileges. Unless otherwise specified, all commands are executed in the `~/email_system` directory. You can quickly create and enter it with `mkdir -p ~/email_system && cd ~/email_system`.

## 0. Directory and File Preparation

1. Create the basic structure: `mkdir -p ~/email_system/{code,model,logs}`.
   - Verification: Running `ls` should show the `code/`, `model/`, and `logs/` directories.
2. Obtain project files: download or copy the complete `code` folder (including `gradio_api/` and `email_system_api.service`) into `~/email_system/code`.
   - Verification: Running `ls code` should show subdirectories such as `backend/`, `frontend/`, `gradio_api/`, etc.

## 1. System and CUDA

1. Check system information: `lsb_release -a && uname -m && lscpu | head -n 1 && free -h`.
   - Verification: From the command output, confirm that the distribution, CPU architecture, and available memory meet the deployment requirements.
2. Install GPU driver and CUDA 13.0 (follow NVIDIA's official instructions using either the `.run` installer or `apt` packages).
   - Verification: `nvidia-smi` output should display the target GPU and `CUDA Version: 13.0`.
3. Fix the server IP: edit `/etc/netplan/*.yaml` (or the corresponding network manager config) to set a static IP, then run `sudo netplan apply`.
   - Verification: `ip addr show <interface>` should display the expected static IP.

## 2. Python Environment

1. Install Python 3.12: `sudo apt update && sudo apt install -y python3.12 python3.12-venv python3.12-dev`.
   - Verification: `python3.12 --version` returns `3.12.x`.
2. Create a virtual environment: `python3.12 -m venv ./py312_test`.
   - Verification: the file `py312_test/bin/activate` exists.
3. `requirements.lock` is uploaded together with the project and is located at `./code/requirements.lock`; no additional download is needed.
   - Verification: `test -f ./code/requirements.lock && echo "requirements.lock ready"` outputs a confirmation message.
4. Install dependencies: `source ./py312_test/bin/activate && pip install --no-cache-dir -r ./code/requirements.lock -i https://mirrors.aliyun.com/pypi/simple --trusted-host mirrors.aliyun.com`.
   - Verification: `pip check` shows no errors, and `python -c "import fastapi"` runs without error.

## 3. Model Download

1. Use the Hugging Face CLI:

   ```bash
   HF_ENDPOINT="https://hf-mirror.com" HF_HUB_DOWNLOAD_TIMEOUT=60 HF_XET_HIGH_PERFORMANCE=1    hf download boardman7/llm-model-ocr --repo-type model --revision main      --local-dir ./model/llm-model-ocr --token <HF_TOKEN>
   
   HF_ENDPOINT="https://hf-mirror.com" HF_HUB_DOWNLOAD_TIMEOUT=60 HF_XET_HIGH_PERFORMANCE=1    hf download boardman7/llm-model-translation --repo-type model --revision main      --local-dir ./model/llm-model-translation --token <HF_TOKEN>
   
   HF_ENDPOINT="https://hf-mirror.com" HF_HUB_DOWNLOAD_TIMEOUT=60 HF_XET_HIGH_PERFORMANCE=1    hf download boardman7/llm-model-main --repo-type model --revision main      --local-dir ./model/llm-model-main --token <HF_TOKEN>
   ```

   - Verification: running `ls model/llm-model-ocr`, `ls model/llm-model-translation`, and `ls model/llm-model-main` should show model files (such as `config.json`).

2. Use ModelScope as a backup download source:

   ```bash
   modelscope download --model boardman6478/llm-model-translation --local_dir './model/llm-model-translation-modelscope'
   modelscope download --model boardman6478/llm-model-main --local_dir './model/llm-model-main-modelscope'
   modelscope download --model Qwen/Qwen3-VL-8B-Instruct --local_dir './model/llm-model-ocr-modelscope'
   ```

   - Verification: `du -sh model/llm-model-*-modelscope` should output sizes greater than zero, indicating the downloads completed successfully.

## 4. Start the API Service

1. Enter the virtual environment: `source ./py312_test/bin/activate`.

   - Verification: `which python` should show a path under `py312_test/bin`.

2. Set GPU environment variables (if you need to specify a GPU):

   ```bash
   export CUDA_DEVICE_ORDER=PCI_BUS_ID
   export CUDA_VISIBLE_DEVICES=1
   ```

   - Verification: `echo $CUDA_DEVICE_ORDER $CUDA_VISIBLE_DEVICES` prints the values you set.

3. Start a debug instance:

   ```bash
   source ./py312_test/bin/activate
   cd code
   uvicorn gradio_api.app:app --host 0.0.0.0 --port 9000 --workers 1 --log-level info
   ```

   - Verification: Access `http://<server-ip>:9000/docs` in a browser, or run `curl http://127.0.0.1:9000/health`; both should return HTTP 200.

## 5. Systemd Auto-Start

1. Install the service file: `sudo install -m 644 code/email_system_api.service /etc/systemd/system/email_system_api.service`.
   - Verification: `test -f /etc/systemd/system/email_system_api.service` succeeds, and `systemctl cat email_system_api` prints the service file content.
2. Load and enable the service: `sudo systemctl daemon-reload && sudo systemctl enable --now email_system_api.service`.
   - Verification: `systemctl is-enabled email_system_api` returns `enabled`, and `systemctl is-active email_system_api` returns `active`.
3. View logs: `sudo journalctl -u email_system_api -f`.
   - Verification: the logs show messages such as `Uvicorn running on http://0.0.0.0:9000` and no ERROR entries.
4. Stop the service: `sudo systemctl stop email_system_api.service`.
   - Verification: `systemctl is-active email_system_api` returns `inactive`.