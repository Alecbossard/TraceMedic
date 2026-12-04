# Intégrations OpenEnv, TRL et PEFT

L’expérience utilise Qwen3‑0.6B et PEFT LoRA. Le modèle émet un jeton parmi les identifiants des appels valides du simulateur. La boucle PyTorch tire les actions et calcule les log-probabilités à partir de la même distribution catégorielle à chaque tour. Les appels, arguments, résultats et scores sont partagés avec les deux adaptateurs d’intégration.

OpenEnv 0.16.0 expose le simulateur avec les types officiels `Action`, `Observation` et `State`. L’adaptateur local et le serveur OpenEnv utilisent tous deux `IncidentEnv`. Le serveur crée une instance distincte par session WebSocket. TRL 1.19.0 expose les méthodes du même simulateur via `environment_factory`, réinitialise chaque trajectoire à partir d’une ligne du jeu de données et récupère le résultat via `get_reward`. Ces intégrations s’exécutent sur CPU dans un environnement séparé. OpenEnv 0.16.0 exige `huggingface_hub>=1.29.0` et le chemin `environment_factory` de TRL exige Transformers 5.2 ou supérieur. [Documentation OpenEnv](https://huggingface.co/docs/openenv/tutorials/mcp-environment) · [Intégration TRL](https://huggingface.co/docs/trl/en/openenv) · [PEFT LoRA](https://huggingface.co/docs/peft/main/package_reference/lora).

## Rejouer les tests locaux

```powershell
uv venv .runtime/openenv --python 3.13
uv pip install --python .runtime/openenv/Scripts/python.exe --torch-backend cpu "torch==2.9.1"
uv pip install --python .runtime/openenv/Scripts/python.exe "openenv==0.16.0" "trl==1.19.0" "transformers==5.13.0" "huggingface-hub==1.33.0" "fastmcp==4.2.6" "accelerate==1.16.0" "datasets==5.2.0" "pytest==9.1.1" "pytest-asyncio==1.4.0"
$env:PYTHONPATH = (Resolve-Path src)
.runtime/openenv/Scripts/python.exe -m pytest --noconftest -q tests/test_rl_openenv.py
```

Les trois tests OpenEnv et simulateur ont réussi sous Windows. Ils couvrent un rejeu complet, l’isolation de deux sessions WebSocket concurrentes et la parité des outils du simulateur avec la classe TRL.

Le test TRL utilise le tokenizer de la révision gelée et un minuscule Qwen3 initialisé localement. Il injecte des réponses déterministes pour vérifier le chemin natif de parsing, de dispatch et d’attribution de la récompense. Le test a réussi avec un score agrégé de 0,5 sur deux trajectoires. Il s’agit d’un test d’intégration.

```powershell
.runtime/openenv/Scripts/python.exe -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen3-0.6B', revision='c1899de289a04d12100db370d81485cdf75e47ca', allow_patterns=['*.json','merges.txt'])"
$env:TRACEMEDIC_TRL_NATIVE_TESTS = '1'
$env:TRL_EXPERIMENTAL_SILENCE = '1'
.runtime/openenv/Scripts/python.exe -m pytest --noconftest -q tests/test_rl_trl_native.py
```

Le serveur OpenEnv peut également être lancé en local.

```powershell
.runtime/openenv/Scripts/python.exe -m uvicorn tracemedic.rl_incidents.openenv_adapter:create_incident_app --factory --host 127.0.0.1 --port 8001
```
