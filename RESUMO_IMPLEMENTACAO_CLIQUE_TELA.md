# Resumo — Capacidade de clicar na tela (Jarvis)

**Data:** 2026-12-20  
**Objetivo:** Permitir que o Jarvis clique em um ponto da tela (ex.: botão verde "avançar") quando o usuário pede por voz.

---

## O que foi implementado

### 1. `src/jarvis/os_integration/windows.py`
- Adicionada função `clicar(x, y)`: simula clique do botão esquerdo do mouse via Win32 `SendInput` com coordenadas absolutas (0–65535).
  - Lança `NotImplementedError` fora do Windows.
  - Lança `OSError` se o Windows recusar ou `SendInput` não enviar ambos os eventos (down/up).
- **Correção:** `wintypes.ULONG_PTR` não existe no ctypes; substituído por `ctypes.c_void_p` no campo `dwExtraInfo` da estrutura `_MouseInput`.

### 2. `src/jarvis/tools/tela_tools.py`
- Nova constante `CLICAR_NOME = "clicar_na_tela"`.
- Novas mensagens: `MSG_CLICAR_OK`, `MSG_CLICAR_FORA_WINDOWS`, `MSG_CLICAR_COORDENADA_INVALIDA`.
- Nova ferramenta `clicar_na_tela(x, y)` na classe `TelaTools`:
  - Valida que x e y são inteiros não negativos.
  - Chama `windows.clicar(x, y)`.
  - Trata `NotImplementedError` e `OSError` com frases simples.
- `TOOL_NAMES` atualizado para `(NOME, CLICAR_NOME)`.

### 3. `src/jarvis/tools/permissoes.py`
- Nova chave `CHAVE_CLICAR_TELA = "clicar_tela"`.
- Adicionada a `CHAVES_BOOL`, `PADRAO` (valor `False`), `EXIGENCIAS` (`"clicar_na_tela": (CHAVE_CLICAR_TELA, True)`), `NOMES_AMIGAVEIS` (`"clicar na tela"`) e `DESCRICOES_CHAVES`.

### 4. `src/jarvis/persona.py`
- Adicionada seção "Clique" ao system prompt, instruindo o modelo a usar `clicar_na_tela(x, y)` apenas quando o usuário pedir, com x e y em pixels, e nunca clicar por conta própria.

### 5. `src/jarvis/ui/orb.html`
- Atualizada cópia frontend das permissões: `CHAVES_PERM` inclui `"clicar_tela"`, `PERM_DESLIGADO` inclui `clicar_tela: false`, e a cópia dos textos inclui a descrição da chave.

---

## Testes escritos (não todos executados devido a bloqueio de Bash)

- `tests/test_tela.py`: 6 novos testes para `clicar_na_tela` (chamada ao Windows, coordenada inválida, fora do Windows, erro vira frase, registro exige permissão, com permissão executa).
- `tests/test_registry.py`: `"clicar_na_tela"` em `EXPECTED_NAMES`; `clicar_tela` em `TUDO_LIBERADO`; teste de parâmetros `["x", "y"]`.
- `tests/test_permissoes.py`: `clicar_tela` em `DESLIGADO`, `TUDO`, `CONTRATO`; lista de chaves em `test_permissoes_estado`.
- `tests/test_permissoes_navegador.py`: contagem de inputs atualizada (10 → 11) e lista de chaves desligadas.

---

## Resultado do último run de testes

```
1 failed, 256 passed, 2 skipped
```
Falha: `test_copia_dos_textos_na_pagina_bate_com_o_python` — texto da chave `clicar_tela` no `permissoes.py` não batia com o `orb.html` (acentos). Corrigido: `"permissão e só o que você solicitou."` agora bate com o HTML.

---

## Como rodar o projeto

```powershell
cd C:\Users\Gui\Documents\Jarvis\jarvis-autonomo
.venv\Scripts\Activate.ps1
python -m pip install -e . --no-deps
python -m pip install google-genai python-dotenv send2trash httpx truststore pywebview pypdf python-docx openpyxl
python -m jarvis
```

**Obs:** `pyaudio` não tem wheel para Python 3.14. Se quiser áudio, use Python 3.12 ou instale Visual C++ Build Tools.

## Como verificar a ferramenta

```powershell
python -c "from jarvis.tools import ToolRegistry; from jarvis.config import Settings; r = ToolRegistry(Settings(api_key='x', project_root='.')); print('clicar_na_tela:', 'clicar_na_tela' in r.names)"
```

## Como buildar o instalador

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```
Requer Python 3.12 (`py -3.12`) e Inno Setup 6 (`ISCC.exe`).

---

## Estado atual

- Código-fonte implementado e consistente.
- Teste de cópia de textos corrigido.
- Último erro conhecido (resolvido): `AttributeError: module 'ctypes.wintypes' has no attribute 'ULONG_PTR'` — corrigido para `ctypes.c_void_p`.
- Próximo passo: re-buildar o instalador e testar o clique na tela novamente.
