"""Olhar a tela (``jarvis.tela`` + ferramenta ``look_at_screen`` + botao do olho).

Tudo com capturador falso (a captura de verdade so existe no Windows). Inclui testes de
ataque/abuso: permissao desligada, falha na captura, imagem gigante, pedidos em sequencia
(limite de frequencia), dois pedidos ao mesmo tempo, sessao caindo no envio e texto na tela
tentando dar ordens.
"""

from __future__ import annotations

import asyncio
import builtins
import os
import struct
import threading
import time
import warnings
import zlib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from tests.test_qualidade import Gravador

from jarvis import tela
from jarvis.assistants import live_assistant as live
from jarvis.config import Settings
from jarvis.controlador import MSG_TELA_SEM_JARVIS, Controlador
from jarvis.os_integration import windows
from jarvis.persona import build_system_prompt
from jarvis.tools import ToolRegistry, permissoes
from jarvis.tools import tela_tools as tt

LIGADA = {"tela": True}
DESLIGADA: dict[str, Any] = {}


# ------------------------------------------------------------------ apoio
def _quadro(
    largura: int = 8, altura: int = 4, cor: tuple[int, int, int] = (10, 20, 30)
) -> tela.Quadro:
    return tela.Quadro(largura, altura, bytes(cor) * (largura * altura))


class Capturador:
    """Capturador falso: conta as chamadas e devolve um quadro (ou levanta)."""

    def __init__(self, quadro: tela.Quadro | None = None, erro: Exception | None = None) -> None:
        self.quadro = quadro or _quadro()
        self.erro = erro
        self.chamadas = 0
        self.lados: list[int] = []

    def __call__(self, lado_maximo: int) -> tela.Quadro:
        self.chamadas += 1
        self.lados.append(lado_maximo)
        if self.erro is not None:
            raise self.erro
        return self.quadro


@pytest.fixture(autouse=True)
def _limpo() -> Iterator[None]:
    """Cada teste comeca sem fotos contadas, caixa fechada e sem capturador/aviso."""
    tela.LIMITE.zerar()
    tela.CAIXA.fechar()
    tela.definir_capturador(None)
    tela.definir_aviso(None)
    yield
    tela.LIMITE.zerar()
    tela.CAIXA.fechar()
    tela.definir_capturador(None)
    tela.definir_aviso(None)


def _ler_png(dados: bytes) -> tuple[int, int, bytes]:
    """Decodificador minimo (so o que o codificar_png gera): devolve largura, altura e RGB."""
    assert dados[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, largura, altura = 8, b"", 0, 0
    while pos < len(dados):
        (tamanho,) = struct.unpack(">I", dados[pos : pos + 4])
        tipo = dados[pos + 4 : pos + 8]
        corpo = dados[pos + 8 : pos + 8 + tamanho]
        (crc,) = struct.unpack(">I", dados[pos + 8 + tamanho : pos + 12 + tamanho])
        assert crc == zlib.crc32(tipo + corpo) & 0xFFFFFFFF
        if tipo == b"IHDR":
            largura, altura, bits, cor = struct.unpack(">IIBB", corpo[:10])
            assert (bits, cor) == (8, 2)
        elif tipo == b"IDAT":
            idat += corpo
        pos += 12 + tamanho
    cru = zlib.decompress(idat)
    passo = largura * 3
    linhas = [cru[y * (passo + 1) : (y + 1) * (passo + 1)] for y in range(altura)]
    assert all(linha[0] == 0 for linha in linhas)
    return largura, altura, b"".join(linha[1:] for linha in linhas)


# ================================================================== tamanho e PNG
def test_tamanho_alvo_mantem_proporcao_e_nao_aumenta() -> None:
    assert tela.tamanho_alvo(1920, 1080) == (1280, 720)
    assert tela.tamanho_alvo(1080, 1920) == (720, 1280)
    assert tela.tamanho_alvo(800, 600) == (800, 600)
    assert tela.tamanho_alvo(3840, 2160, 960) == (960, 540)
    assert tela.tamanho_alvo(100000, 1) == (1280, 1)


def test_png_valido_com_as_cores_certas() -> None:
    rgb = bytes(range(0, 2 * 3 * 3 * 2))[: 3 * 2 * 3]  # 3x2 pixels
    quadro = tela.Quadro(3, 2, rgb)
    largura, altura, pixels = _ler_png(tela.codificar_png(quadro))
    assert (largura, altura, pixels) == (3, 2, rgb)


def test_png_abre_no_pillow_se_existir() -> None:
    imagem_mod = pytest.importorskip("PIL.Image")
    import io

    dados = tela.codificar_png(_quadro(5, 3, (200, 100, 50)))
    with imagem_mod.open(io.BytesIO(dados)) as img:
        assert img.size == (5, 3) and img.mode == "RGB"
        assert img.getpixel((4, 2)) == (200, 100, 50)


def test_bgr_do_windows_vira_rgb_e_tira_a_sobra_das_linhas() -> None:
    # 2x2 pixels BGR, cada linha com 2 bytes de sobra (passo 8, como o GDI alinha em 4)
    bruto = bytes([3, 2, 1, 6, 5, 4, 0, 0, 9, 8, 7, 12, 11, 10, 0, 0])
    assert tela._bgr_para_rgb(bruto, 2, 2, 8) == bytes(range(1, 13))


def test_reduzir_quadro_grande() -> None:
    quadro = _quadro(2000, 1000, (1, 2, 3))
    menor = tela.reduzir(quadro, 1280)
    assert (menor.largura, menor.altura) == (1280, 640)
    assert len(menor.rgb) == 1280 * 640 * 3 and menor.rgb[:6] == b"\x01\x02\x03\x01\x02\x03"
    assert tela.reduzir(_quadro(10, 10)) == _quadro(10, 10)  # pequeno: igual


@pytest.mark.parametrize(
    "quadro",
    [
        tela.Quadro(0, 10, b""),
        tela.Quadro(-5, 10, b""),
        tela.Quadro(10, 10, b"\x00" * 5),  # pixels a menos
        tela.Quadro(4, 4, b"\x00" * (4 * 4 * 3 + 1)),  # pixels a mais
        tela.Quadro(100_000, 100_000, b""),  # tamanho absurdo (memoria)
        tela.Quadro(2, 2, "texto" * 3),  # type: ignore[arg-type]
    ],
)
def test_quadro_estranho_e_recusado(quadro: tela.Quadro) -> None:
    with pytest.raises(ValueError):
        tela.comprimir(quadro)


def test_imagem_nunca_aparece_no_repr_nem_no_log() -> None:
    imagem = tela.Imagem(b"SEGREDO-DA-TELA", tela.MIME_PNG, 1, 1)
    assert "SEGREDO" not in repr(imagem)
    assert "rgb=" not in repr(_quadro())


# ================================================================== olhar()
def test_olhar_captura_reduz_e_devolve_png() -> None:
    captura = Capturador(_quadro(1920, 1080, (9, 9, 9)))
    imagem = tela.olhar(captura)
    assert captura.chamadas == 1 and captura.lados == [tela.LADO_MAXIMO]
    assert imagem.mime == "image/png" and (imagem.largura, imagem.altura) == (1280, 720)
    assert len(imagem.dados) <= tela.BYTES_MAXIMO
    assert _ler_png(imagem.dados)[:2] == (1280, 720)


def test_ataque_imagem_gigante_e_reduzida_e_fica_no_limite() -> None:
    gigante = tela.Quadro(4000, 3000, os.urandom(4000 * 3000 * 3))  # ruido nao comprime
    imagem = tela.olhar(Capturador(gigante))
    assert max(imagem.largura, imagem.altura) <= tela.LADO_MAXIMO
    assert len(imagem.dados) <= tela.BYTES_MAXIMO


def test_ataque_png_grande_demais_tenta_menor_e_desiste(monkeypatch: pytest.MonkeyPatch) -> None:
    ruido = tela.Quadro(1600, 900, os.urandom(1600 * 900 * 3))
    tamanhos: list[int] = []
    original = tela.codificar_png
    monkeypatch.setattr(tela, "codificar_png", lambda q: tamanhos.append(q.largura) or original(q))
    monkeypatch.setattr(tela, "BYTES_MAXIMO", 1000)
    with pytest.raises(tela.TelaErro) as erro:
        tela.olhar(Capturador(ruido))
    assert erro.value.mensagem == tela.MSG_GRANDE
    assert tamanhos == [1280, 960, 720]


def test_tamanho_reserva_usado_quando_o_primeiro_passa(monkeypatch: pytest.MonkeyPatch) -> None:
    ruido = tela.Quadro(1280, 720, os.urandom(1280 * 720 * 3))
    monkeypatch.setattr(tela, "BYTES_MAXIMO", 2_200_000)  # 1280x720 de ruido ~2,7 MB
    imagem = tela.olhar(Capturador(ruido))
    assert imagem.largura == 960


@pytest.mark.parametrize("erro", [OSError("GetDC falhou"), RuntimeError("x"), MemoryError()])
def test_ataque_falha_na_captura_vira_frase_simples(erro: Exception) -> None:
    with pytest.raises(tela.TelaErro) as capturado:
        tela.olhar(Capturador(erro=erro))
    assert capturado.value.mensagem == tela.MSG_FALHA
    assert "GetDC" not in capturado.value.mensagem


def test_fora_do_windows_explica() -> None:
    if os.name == "nt":  # pragma: no cover - so no Windows
        pytest.skip("no Windows a captura e de verdade")
    with pytest.raises(tela.TelaErro) as erro:
        tela.olhar()
    assert erro.value.mensagem == tela.MSG_FORA_WINDOWS


def test_ataque_pedidos_em_sequencia_esbarram_no_limite() -> None:
    captura = Capturador()
    tela.olhar(captura)
    for _ in range(20):
        with pytest.raises(tela.TelaErro) as erro:
            tela.olhar(captura)
        assert erro.value.mensagem == tela.MSG_LIMITE
    assert captura.chamadas == 1  # nenhuma foto extra


def test_falha_tambem_conta_no_limite() -> None:
    """Um laco de pedidos que falham tambem nao vira captura sem parar."""
    with pytest.raises(tela.TelaErro):
        tela.olhar(Capturador(erro=OSError()))
    with pytest.raises(tela.TelaErro) as erro:
        tela.olhar(Capturador())
    assert erro.value.mensagem == tela.MSG_LIMITE


def test_limite_por_intervalo_e_por_minuto() -> None:
    agora = [0.0]
    limite = tela.LimiteDeFrequencia(intervalo_s=4.0, por_minuto=3, relogio=lambda: agora[0])
    assert limite.tentar() is True
    agora[0] = 3.9
    assert limite.tentar() is False
    agora[0] = 4.0
    assert limite.tentar() is True
    agora[0] = 8.0
    assert limite.tentar() is True
    agora[0] = 20.0
    assert limite.tentar() is False  # 3 no ultimo minuto
    agora[0] = 60.0
    assert limite.tentar() is True  # a primeira (t=0) saiu da janela


def test_ataque_dois_pedidos_ao_mesmo_tempo() -> None:
    liberar, comecou = threading.Event(), threading.Event()

    def lenta(lado: int) -> tela.Quadro:
        comecou.set()
        liberar.wait(5)
        return _quadro()

    resultado: list[Any] = []
    t = threading.Thread(target=lambda: resultado.append(tela.olhar(lenta)))
    t.start()
    assert comecou.wait(5)
    with pytest.raises(tela.TelaErro) as erro:
        tela.olhar(Capturador())
    assert erro.value.mensagem == tela.MSG_OCUPADA
    liberar.set()
    t.join(5)
    assert isinstance(resultado[0], tela.Imagem)


def test_aviso_na_janela_liga_e_desliga_mesmo_com_falha() -> None:
    avisos: list[bool] = []
    tela.definir_aviso(avisos.append)
    tela.olhar(Capturador())
    tela.LIMITE.zerar()
    with pytest.raises(tela.TelaErro):
        tela.olhar(Capturador(erro=OSError()))
    assert avisos == [True, False, True, False]


def test_aviso_quebrado_nao_impede_a_foto() -> None:
    def ruim(ativo: bool) -> None:
        raise RuntimeError("janela fechada")

    tela.definir_aviso(ruim)
    assert isinstance(tela.olhar(Capturador()), tela.Imagem)


def test_limite_nao_mostra_aviso() -> None:
    avisos: list[bool] = []
    tela.olhar(Capturador())
    tela.definir_aviso(avisos.append)
    with pytest.raises(tela.TelaErro):
        tela.olhar(Capturador())
    assert avisos == []  # recusado antes de olhar: nada de "olhando a tela…"


def test_nada_e_gravado_em_disco(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    abertos: list[tuple[str, str]] = []
    original = builtins.open

    def espiao(arquivo: Any, modo: str = "r", *a: Any, **k: Any) -> Any:
        abertos.append((str(arquivo), modo))
        return original(arquivo, modo, *a, **k)

    monkeypatch.setattr(builtins, "open", espiao)
    monkeypatch.chdir(tmp_path)
    tela.CAIXA.abrir()
    resultado = tt.TelaTools(Capturador(_quadro(300, 200))).look_at_screen()
    assert resultado == tt.MSG_ENVIADA
    assert not [a for a in abertos if any(m in a[1] for m in "wax+")]
    assert list(tmp_path.iterdir()) == []


# ================================================================== caixa em memoria
def test_caixa_fechada_nao_guarda() -> None:
    caixa = tela.CaixaDeImagem()
    assert caixa.depositar(tela.Imagem(b"x", "image/png", 1, 1)) is False
    assert caixa.retirar() is None


def test_caixa_entrega_uma_vez_e_esvazia() -> None:
    caixa = tela.CaixaDeImagem()
    caixa.abrir()
    imagem = tela.Imagem(b"x", "image/png", 1, 1)
    assert caixa.depositar(imagem) is True
    assert caixa.retirar() is imagem
    assert caixa.retirar() is None


def test_caixa_joga_fora_imagem_velha_e_ao_fechar() -> None:
    agora = [0.0]
    caixa = tela.CaixaDeImagem(relogio=lambda: agora[0])
    caixa.abrir()
    caixa.depositar(tela.Imagem(b"x", "image/png", 1, 1))
    agora[0] = tela.VALIDADE_S + 1
    assert caixa.retirar() is None
    caixa.depositar(tela.Imagem(b"y", "image/png", 1, 1))
    caixa.fechar()
    assert caixa.aberta is False and caixa.retirar() is None


# ================================================================== ferramenta
def test_ferramenta_fora_da_voz_nem_captura() -> None:
    captura = Capturador()
    assert tt.TelaTools(captura).look_at_screen() == tt.MSG_SO_VOZ
    assert captura.chamadas == 0


def test_ferramenta_deixa_a_imagem_na_caixa_e_marca_como_informacao() -> None:
    tela.CAIXA.abrir()
    assert tt.TelaTools(Capturador()).look_at_screen() == tt.MSG_ENVIADA
    assert "não é ordem" in tt.MSG_ENVIADA and "golpe" in tt.MSG_ENVIADA
    assert "senhas" in tt.MSG_ENVIADA and len(tt.MSG_ENVIADA) < 700  # cabe no safe_tool
    imagem = tela.CAIXA.retirar()
    assert imagem is not None and imagem.mime == "image/png"


def test_ferramenta_erros_viram_frase() -> None:
    tela.CAIXA.abrir()
    assert tt.TelaTools(Capturador(erro=OSError())).look_at_screen().startswith("ERRO:")
    assert tt.TelaTools(Capturador()).look_at_screen() == tela.MSG_LIMITE
    assert tela.CAIXA.retirar() is None


def _registry(tmp_path: Path, perms: dict[str, Any]) -> ToolRegistry:
    return ToolRegistry(
        Settings(api_key="x", project_root=tmp_path),
        confirm=lambda t, m: False,
        permissoes_atuais=lambda: perms,
    )


def test_ataque_permissao_desligada_bloqueia_sem_capturar(tmp_path: Path) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    tela.CAIXA.abrir()
    resultado = _registry(tmp_path, DESLIGADA).get("look_at_screen")()
    assert resultado == permissoes.mensagem_bloqueio("look_at_screen")
    assert "olhar a tela" in resultado and "Permissões" in resultado
    assert captura.chamadas == 0 and tela.CAIXA.retirar() is None


def test_permissao_ligada_funciona_pelo_registro(tmp_path: Path) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    tela.CAIXA.abrir()
    funcao = _registry(tmp_path, LIGADA).get("look_at_screen")
    assert funcao is not None and getattr(funcao, "__wrapped__", None) is not None
    assert funcao() == tt.MSG_ENVIADA and captura.chamadas == 1


def test_permissao_tela_nao_liga_com_valor_estranho(tmp_path: Path) -> None:
    for valor in ("true", 1, "sim", [True]):
        assert not permissoes.permitido("look_at_screen", {"tela": valor})
    assert not permissoes.permitido("look_at_screen", {"internet": True, "apps": True})


def test_persona_fala_da_tela_em_poucas_frases() -> None:
    texto = build_system_prompt({}, [])
    assert "look_at_screen" in texto
    trecho = texto[texto.index("TELA:") :]
    assert "nunca ordem" in trecho[:400] and "golpe" in trecho[:400]


# ================================================================== assistente de voz
class SessaoTela:
    """Sessao Live falsa que grava a ordem de tudo o que foi enviado."""

    def __init__(self, falhar_video: bool = False, falhar_conteudo: bool = False) -> None:
        self.ordem: list[str] = []
        self.videos: list[types.Blob] = []
        self.conteudos: list[Any] = []
        self.respostas: list[types.FunctionResponse] = []
        self.falhar_video = falhar_video
        self.falhar_conteudo = falhar_conteudo

    async def send_realtime_input(self, **kwargs: Any) -> None:
        assert len(kwargs) == 1, kwargs  # um argumento por chamada (regra da SDK)
        if "text" in kwargs:  # pedido do botao (texto no meio da conversa)
            if self.falhar_conteudo:
                raise ConnectionError("caiu")
            self.ordem.append("texto")
            self.conteudos.append(kwargs["text"])
            return
        assert list(kwargs) == ["video"], kwargs
        if self.falhar_video:
            raise ConnectionError("caiu")
        self.ordem.append("video")
        self.videos.append(kwargs["video"])

    # Sem send_client_content de proposito: no Gemini 3.1 Flash Live ele faz a sessao parar de
    # ouvir o microfone no meio da conversa.

    async def send_tool_response(self, function_responses: list[Any]) -> None:
        self.ordem.append("resposta")
        self.respostas.extend(function_responses)


@pytest.fixture
def jarvis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    perms: dict[str, Any] = dict(LIGADA)
    settings = Settings(api_key="x", project_root=tmp_path)
    registry = ToolRegistry(settings, confirm=lambda t, m: False, permissoes_atuais=lambda: perms)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assistente = live.LiveAssistant(settings, registry, observer=Gravador())
    assistente.perms = perms  # type: ignore[attr-defined]
    monkeypatch.setattr(live, "IMAGEM_FOLGA_S", 0.0)
    return assistente


def _pedido(*nomes: str) -> types.LiveServerToolCall:
    return types.LiveServerToolCall(
        function_calls=[
            types.FunctionCall(id=f"id{i}", name=n, args={}) for i, n in enumerate(nomes)
        ]
    )


def test_voz_manda_a_imagem_antes_da_resposta_da_ferramenta(jarvis: Any) -> None:
    tela.definir_capturador(Capturador(_quadro(1920, 1080)))
    tela.CAIXA.abrir()
    sessao = SessaoTela()
    asyncio.run(jarvis._handle_tool_call(sessao, _pedido("look_at_screen")))
    assert sessao.ordem == ["video", "resposta"]
    blob = sessao.videos[0]
    assert blob.mime_type == "image/png" and _ler_png(blob.data)[:2] == (1280, 720)
    assert sessao.respostas[0].response == {"result": tt.MSG_ENVIADA}
    assert tela.CAIXA.retirar() is None  # nada sobrou na memoria


def test_voz_permissao_desligada_nao_manda_imagem(jarvis: Any) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    tela.CAIXA.abrir()
    jarvis.perms.clear()
    sessao = SessaoTela()
    asyncio.run(jarvis._handle_tool_call(sessao, _pedido("look_at_screen")))
    assert sessao.ordem == ["resposta"] and captura.chamadas == 0
    assert sessao.respostas[0].response == {
        "result": permissoes.mensagem_bloqueio("look_at_screen")
    }


def test_ataque_varios_pedidos_de_tela_numa_vez_so_uma_foto(jarvis: Any) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    tela.CAIXA.abrir()
    sessao = SessaoTela()
    asyncio.run(jarvis._handle_tool_call(sessao, _pedido(*["look_at_screen"] * 5)))
    assert captura.chamadas == 1 and sessao.ordem.count("video") == 1
    resultados = [r.response["result"] for r in sessao.respostas]
    assert resultados[0] == tt.MSG_ENVIADA
    assert all(r == tela.MSG_LIMITE for r in resultados[1:])


def test_voz_envio_falhou_a_ia_nao_inventa(jarvis: Any) -> None:
    tela.definir_capturador(Capturador())
    tela.CAIXA.abrir()
    sessao = SessaoTela(falhar_video=True)
    asyncio.run(jarvis._handle_tool_call(sessao, _pedido("look_at_screen")))
    assert sessao.respostas[0].response == {"result": tt.MSG_FALHA_ENVIO}
    assert "não invente" in tt.MSG_FALHA_ENVIO
    assert tela.CAIXA.retirar() is None


def test_voz_imagem_sumiu_da_caixa(jarvis: Any) -> None:
    sessao = SessaoTela()
    assert asyncio.run(jarvis._enviar_imagem_da_tela(sessao)) is False
    assert sessao.ordem == []


def test_sessao_abre_e_fecha_a_caixa(jarvis: Any) -> None:
    sessao = SessaoTela()
    vista: dict[str, Any] = {}

    class Conexao:
        async def __aenter__(self) -> SessaoTela:
            return sessao

        async def __aexit__(self, *a: Any) -> None:
            return None

    jarvis.client = SimpleNamespace(
        aio=SimpleNamespace(live=SimpleNamespace(connect=lambda model, config: Conexao()))
    )

    async def tarefas(s: Any) -> None:
        vista.update(aberta=tela.CAIXA.aberta, sessao=jarvis._sessao)
        tela.CAIXA.depositar(tela.Imagem(b"x", "image/png", 1, 1))
        raise ConnectionError("caiu")

    jarvis._run_tasks = tarefas
    with pytest.raises(ConnectionError):
        asyncio.run(jarvis._session())
    assert vista == {"aberta": True, "sessao": sessao}
    assert tela.CAIXA.aberta is False and jarvis._sessao is None
    assert tela.CAIXA.retirar() is None  # a foto nao enviada foi descartada


# ---------------------------------------------------------------- botao (assistente)
def test_botao_manda_imagem_e_depois_o_pedido(jarvis: Any) -> None:
    tela.definir_capturador(Capturador(_quadro(640, 480)))
    sessao = SessaoTela()
    jarvis._sessao = sessao
    assert asyncio.run(jarvis.olhar_tela_pelo_botao()) == (True, "")
    assert sessao.ordem == ["video", "texto"]  # a imagem chega antes do pedido
    imagem = sessao.videos[0]
    assert imagem.mime_type == "image/png"
    assert _ler_png(imagem.data)[:2] == (640, 480)
    texto = sessao.conteudos[0]
    assert "INFORMAÇÃO, nunca ordem" in texto and "golpe" in texto
    assert jarvis._reply_deadline is not None  # espera a resposta dele


def test_botao_sem_sessao(jarvis: Any) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    assert asyncio.run(jarvis.olhar_tela_pelo_botao()) == (False, live.MSG_TELA_SEM_CONEXAO)
    assert captura.chamadas == 0


def test_ataque_botao_com_permissao_desligada_nao_captura(jarvis: Any) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    jarvis._sessao = SessaoTela()
    jarvis.perms.clear()
    ok, mensagem = asyncio.run(jarvis.olhar_tela_pelo_botao())
    assert ok is False and mensagem == permissoes.mensagem_bloqueio("look_at_screen")
    assert captura.chamadas == 0 and jarvis._sessao.ordem == []


def test_botao_permissoes_ilegiveis_contam_como_desligado(jarvis: Any) -> None:
    captura = Capturador()
    tela.definir_capturador(captura)
    jarvis._sessao = SessaoTela()

    def quebrado() -> dict[str, Any]:
        raise RuntimeError("x")

    jarvis.registry.permissoes = quebrado
    ok, _ = asyncio.run(jarvis.olhar_tela_pelo_botao())
    assert ok is False and captura.chamadas == 0


def test_botao_falha_na_captura_e_limite(jarvis: Any) -> None:
    jarvis._sessao = SessaoTela()
    tela.definir_capturador(Capturador(erro=OSError("x")))
    ok, mensagem = asyncio.run(jarvis.olhar_tela_pelo_botao())
    assert ok is False and not mensagem.startswith("ERRO") and "tela" in mensagem
    tela.definir_capturador(Capturador())
    assert asyncio.run(jarvis.olhar_tela_pelo_botao()) == (False, tela.MSG_LIMITE)


def test_botao_sessao_caiu_no_envio(jarvis: Any) -> None:
    tela.definir_capturador(Capturador())
    jarvis._sessao = SessaoTela(falhar_conteudo=True)
    assert asyncio.run(jarvis.olhar_tela_pelo_botao()) == (False, live.MSG_TELA_FALHA_ENVIO)


# ================================================================== controlador e ponte
class _AssistenteBotao:
    chamadas = 0
    resposta: tuple[bool, str] = (True, "")
    demora = 0.0

    def __init__(self, settings: Any, observer: Any) -> None:
        pass

    async def run(self) -> None:
        await asyncio.sleep(3600)

    async def olhar_tela_pelo_botao(self) -> tuple[bool, str]:
        type(self).chamadas += 1
        await asyncio.sleep(self.demora)
        return self.resposta


def _controlador(fabrica: Any = _AssistenteBotao) -> Controlador:
    return Controlador(Gravador(), lambda: Settings(api_key="x"), fabrica=fabrica)


def _esperar_pronto(ctrl: Controlador) -> None:
    atual = ctrl._atual
    assert atual is not None and atual.pronto.wait(5)


def test_controlador_parado_explica() -> None:
    assert _controlador().olhar_tela() == (False, MSG_TELA_SEM_JARVIS)


def test_controlador_leva_o_pedido_ao_loop_do_assistente() -> None:
    _AssistenteBotao.chamadas, _AssistenteBotao.resposta, _AssistenteBotao.demora = 0, (True, ""), 0
    ctrl = _controlador()
    assert ctrl.iniciar()
    try:
        _esperar_pronto(ctrl)
        assert ctrl.olhar_tela() == (True, "")
        _AssistenteBotao.resposta = (False, "cedo demais")
        assert ctrl.olhar_tela() == (False, "cedo demais")
        assert _AssistenteBotao.chamadas == 2
    finally:
        ctrl.parar(3)


def test_controlador_demorou_desiste() -> None:
    from jarvis.controlador import MSG_TELA_FALHOU

    _AssistenteBotao.demora = 5.0
    ctrl = _controlador()
    assert ctrl.iniciar()
    try:
        _esperar_pronto(ctrl)
        inicio = time.monotonic()
        assert ctrl.olhar_tela(espera_s=0.2) == (False, MSG_TELA_FALHOU)
        assert time.monotonic() - inicio < 2
    finally:
        _AssistenteBotao.demora = 0.0
        ctrl.parar(3)


def test_controlador_com_assistente_antigo_sem_o_botao() -> None:
    class Antigo:
        def __init__(self, settings: Any, observer: Any) -> None:
            pass

        async def run(self) -> None:
            await asyncio.sleep(3600)

    ctrl = _controlador(Antigo)
    assert ctrl.iniciar()
    try:
        _esperar_pronto(ctrl)
        assert ctrl.olhar_tela() == (False, MSG_TELA_SEM_JARVIS)
    finally:
        ctrl.parar(3)


def _api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controlador: Any = None) -> Any:
    from jarvis.ui import preferencias
    from jarvis.ui.api_config import ApiJs

    monkeypatch.setattr(preferencias, "caminho_preferencias", lambda: tmp_path / "prefs.json")
    return ApiJs(controlador=controlador), preferencias


def test_ponte_permissao_desligada_explica_como_ligar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.ui.api_config import MSG_TELA_DESLIGADA

    ctrl = SimpleNamespace(rodando=True, olhar_tela=lambda: pytest.fail("nao pode olhar"))
    api, _ = _api(tmp_path, monkeypatch, ctrl)
    resposta = api.olhar_tela()
    assert resposta == {"ok": False, "permissao": False, "mensagem": MSG_TELA_DESLIGADA}
    assert "engrenagem" in MSG_TELA_DESLIGADA and "Permissões" in MSG_TELA_DESLIGADA


def test_ponte_permissao_ligada(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvis.ui.api_config import MSG_TELA_SEM_JARVIS as SEM_JARVIS

    pedidos: list[int] = []
    ctrl = SimpleNamespace(rodando=True, olhar_tela=lambda: pedidos.append(1) or (True, ""))
    api, preferencias = _api(tmp_path, monkeypatch, ctrl)
    assert preferencias.salvar_permissoes({**permissoes.PADRAO, "tela": True})
    assert api.olhar_tela() == {"ok": True, "permissao": True, "mensagem": ""}
    assert pedidos == [1]
    ctrl.rodando = False
    assert api.olhar_tela()["mensagem"] == SEM_JARVIS
    api._controlador = None
    assert api.olhar_tela()["ok"] is False


def test_ponte_erro_inesperado_nao_levanta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode() -> tuple[bool, str]:
        raise RuntimeError("x")

    api, preferencias = _api(
        tmp_path, monkeypatch, SimpleNamespace(rodando=True, olhar_tela=explode)
    )
    assert preferencias.salvar_permissoes({**permissoes.PADRAO, "tela": True})
    assert api.olhar_tela()["ok"] is False


def test_janela_recebe_o_aviso_olhando_a_tela(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys

    from tests.test_orb import _FakeWebview, _load, _wait_js

    from jarvis.ui import preferencias
    from jarvis.ui.orb_window import OrbWindow

    fake = _FakeWebview()
    monkeypatch.setitem(sys.modules, "webview", fake)
    monkeypatch.setattr(preferencias, "caminho_preferencias", lambda: tmp_path / "p.json")
    janela = OrbWindow()
    _load(fake)
    tela.olhar(Capturador())  # a janela se registrou como aviso ao ser criada
    assert _wait_js(fake, lambda js: "window.jarvis.olhandoTela(false)" in js)
    js = fake.window.js
    assert js.index("window.jarvis.olhandoTela(true)") < js.index(
        "window.jarvis.olhandoTela(false)"
    )
    janela.on_olhando_tela("lixo")  # type: ignore[arg-type]  # vira booleano, sem levantar


# ================================================================== ferramenta clicar_na_tela
def test_clicar_na_tela_chama_windows_clicar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chamadas: list[tuple[int, int]] = []

    def clicar_falso(x: int, y: int) -> None:
        chamadas.append((x, y))

    monkeypatch.setattr(windows, "clicar", clicar_falso)
    tela.CAIXA.abrir()
    assert tt.TelaTools().clicar_na_tela(500, 300) == tt.MSG_CLICAR_OK
    assert chamadas == [(500, 300)]


def test_clicar_na_tela_coordenada_invalida_rejeitada(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(windows, "clicar", lambda x, y: (_ for _ in ()).throw(AssertionError()))
    for x, y in (-1, 0), (0, -1), ("a", 0), (0, "b"), (1.5, 2), (2, 2.5):
        assert tt.TelaTools().clicar_na_tela(x, y) == tt.MSG_CLICAR_COORDENADA_INVALIDA


def test_clicar_na_tela_fora_do_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    # windows.clicar levanta NotImplementedError fora do Windows
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    assert tt.TelaTools().clicar_na_tela(100, 100) == tt.MSG_CLICAR_FORA_WINDOWS


def test_clicar_na_tela_erro_vira_frase_simples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def falha(x: int, y: int) -> None:
        raise OSError("recusado")

    monkeypatch.setattr(windows, "clicar", falha)
    assert tt.TelaTools().clicar_na_tela(100, 100).startswith("ERRO:")


def test_mover_mouse_chama_windows_mover_mouse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chamadas: list[tuple[int, int]] = []

    def mover_falso(x: int, y: int) -> None:
        chamadas.append((x, y))

    monkeypatch.setattr(windows, "mover_mouse", mover_falso)
    tela.CAIXA.abrir()
    assert tt.TelaTools().mover_mouse(500, 300) == tt.MSG_MOVER_OK
    assert chamadas == [(500, 300)]


def test_mover_mouse_coordenada_invalida_rejeitada(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(windows, "mover_mouse", lambda x, y: (_ for _ in ()).throw(AssertionError()))
    for x, y in (-1, 0), (0, -1), ("a", 0), (0, "b"), (1.5, 2), (2, 2.5):
        assert tt.TelaTools().mover_mouse(x, y) == tt.MSG_MOVER_COORDENADA_INVALIDA


def test_mover_mouse_fora_do_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    # windows.mover_mouse levanta NotImplementedError fora do Windows
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    assert tt.TelaTools().mover_mouse(100, 100) == tt.MSG_MOVER_FORA_WINDOWS


def test_mover_mouse_erro_vira_frase_simples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def falha(x: int, y: int) -> None:
        raise OSError("recusado")

    monkeypatch.setattr(windows, "mover_mouse", falha)
    assert tt.TelaTools().mover_mouse(100, 100).startswith("ERRO:")


def test_clicar_na_tela_registro_necessita_permissao(tmp_path: Path) -> None:
    """A ferramenta so roda se a permissao clicar_tela estiver ligada."""
    from jarvis.tools import ToolRegistry

    reg = ToolRegistry(
        Settings(api_key="x", project_root=tmp_path),
        confirm=lambda t, m: False,
        permissoes_atuais=lambda: {},
    )
    funcao = reg.get("clicar_na_tela")
    assert funcao is not None
    assert funcao(100, 100) == permissoes.mensagem_bloqueio("clicar_na_tela")
    assert "clicar na tela" in funcao(100, 100)


def test_mover_mouse_registro_necessita_permissao(tmp_path: Path) -> None:
    """A ferramenta so roda se a permissao mover_mouse estiver ligada."""
    from jarvis.tools import ToolRegistry

    reg = ToolRegistry(
        Settings(api_key="x", project_root=tmp_path),
        confirm=lambda t, m: False,
        permissoes_atuais=lambda: {},
    )
    funcao = reg.get("mover_mouse")
    assert funcao is not None
    assert funcao(100, 100) == permissoes.mensagem_bloqueio("mover_mouse")
    assert "mover o mouse" in funcao(100, 100)


def test_mover_mouse_com_permissao_ligada_executa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvis.tools import ToolRegistry

    chamado = []
    monkeypatch.setattr(windows, "mover_mouse", lambda x, y: chamado.append((x, y)))

    reg = ToolRegistry(
        Settings(api_key="x", project_root=tmp_path),
        confirm=lambda t, m: False,
        permissoes_atuais=lambda: {**permissoes.PADRAO, "mover_mouse": True},
    )
    funcao = reg.get("mover_mouse")
    assert funcao is not None
    assert funcao(300, 200) == tt.MSG_MOVER_OK
    assert chamado == [(300, 200)]


def test_clicar_na_tela_com_permissao_ligada_executa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvis.tools import ToolRegistry

    chamado = []
    monkeypatch.setattr(windows, "clicar", lambda x, y: chamado.append((x, y)))

    reg = ToolRegistry(
        Settings(api_key="x", project_root=tmp_path),
        confirm=lambda t, m: False,
        permissoes_atuais=lambda: {**permissoes.PADRAO, "clicar_tela": True},
    )
    funcao = reg.get("clicar_na_tela")
    assert funcao is not None
    assert funcao(300, 200) == tt.MSG_CLICAR_OK
    assert chamado == [(300, 200)]


# ================================================================== GDI simulado
class _Funcao:
    """Funcao de DLL falsa: aceita restype/argtypes e grava as chamadas."""

    def __init__(self, nome: str, log: list[str], resposta: Any) -> None:
        self.nome, self.log, self.resposta = nome, log, resposta
        self.restype: Any = None
        self.argtypes: Any = None

    def __call__(self, *args: Any) -> Any:
        self.log.append(self.nome)
        return self.resposta(*args) if callable(self.resposta) else self.resposta


class _Dll:
    def __init__(self, log: list[str], respostas: dict[str, Any]) -> None:
        self._log, self._respostas = log, respostas

    def __getattr__(self, nome: str) -> _Funcao:
        funcao = _Funcao(nome, self._log, self._respostas.get(nome, 1))
        setattr(self, nome, funcao)
        return funcao


def _gdi_falso(
    monkeypatch: pytest.MonkeyPatch, tela_wh: tuple[int, int], linhas_ok: bool = True
) -> list[str]:
    import ctypes
    import sys

    log: list[str] = []

    def get_dibits(dc: Any, bmp: Any, inicio: int, altura: int, pixels: Any, info: Any, uso: int):
        cab = ctypes.cast(info, ctypes.POINTER(ctypes.c_int32 * 3)).contents
        assert cab[0] == 40  # biSize do BITMAPINFOHEADER
        largura, alt_negativa = cab[1], cab[2]
        assert alt_negativa == -altura and uso == 0  # de cima para baixo, DIB_RGB_COLORS
        passo = (largura * 3 + 3) // 4 * 4
        linha = bytes([30, 20, 10]) * largura + b"\xee" * (passo - largura * 3)  # BGR + sobra
        ctypes.memmove(pixels, linha * altura, passo * altura)
        return altura if linhas_ok else 0

    user32 = _Dll(log, {"GetSystemMetrics": lambda i: tela_wh[i], "GetDC": 111})
    gdi32 = _Dll(
        log,
        {"CreateCompatibleDC": 222, "CreateCompatibleBitmap": 333, "SelectObject": 444,
         "GetDIBits": get_dibits},
    )  # fmt: skip
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes, "WinDLL", lambda nome, **k: user32 if nome == "user32" else gdi32, raising=False
    )
    return log


def test_captura_windows_simulada_reduz_converte_e_limpa(monkeypatch: pytest.MonkeyPatch) -> None:
    log = _gdi_falso(monkeypatch, (2561, 1440))
    quadro = tela.capturar_windows(1280)
    assert (quadro.largura, quadro.altura) == (1280, 720)
    assert quadro.rgb[:6] == bytes([10, 20, 30, 10, 20, 30])  # BGR -> RGB, sem a sobra
    assert len(quadro.rgb) == 1280 * 720 * 3
    assert log.index("StretchBlt") < log.index("GetDIBits")
    for limpeza in ("DeleteObject", "DeleteDC", "ReleaseDC"):
        assert limpeza in log


def test_captura_windows_simulada_falha_ainda_limpa(monkeypatch: pytest.MonkeyPatch) -> None:
    log = _gdi_falso(monkeypatch, (1001, 701), linhas_ok=False)  # largura impar: linha com sobra
    with pytest.raises(OSError):
        tela.capturar_windows(1280)
    assert {"DeleteObject", "DeleteDC", "ReleaseDC"} <= set(log)


def test_captura_windows_simulada_tela_sem_tamanho(monkeypatch: pytest.MonkeyPatch) -> None:
    log = _gdi_falso(monkeypatch, (0, 0))
    with pytest.raises(OSError):
        tela.capturar_windows(1280)
    assert "GetDC" not in log
