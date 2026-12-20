# Partedemin Archiver

> Conhecimento não deve encontrar barreiras.

Biblioteca digital comunitária, open source e de acesso livre: livros e
podcasts em domínio público ou sob licença que permite distribuição,
sem conta para ler, baixar, ouvir ou contribuir.

## Rodar localmente

Requisito: Python 3.10+ (nenhuma dependência externa).

```bash
python3 app.py
# abre em http://localhost:8000
```

Na primeira execução o banco (`partedemin.db`, SQLite) é criado, as
categorias são semeadas e 4 obras de domínio público entram no acervo
(Dom Casmurro, Memórias Póstumas de Brás Cubas, Os Lusíadas e
The Adventures of Sherlock Holmes — textos do Project Gutenberg).

## Administração

- Painel: `/admin` (não aparece no menu público)
- Usuário: `admin`
- Senha: gerada na primeira execução e salva em `ADMIN_CREDENTIALS.txt`,
  ou definida pela variável de ambiente `ADMIN_PASSWORD` antes da
  primeira execução.

No painel dá para editar metadados, corrigir autor/categoria, substituir
capa e arquivo, excluir publicações (com os arquivos, sem órfãos),
ver estatísticas reais e consultar denúncias.

## Variáveis de ambiente

| Variável | Padrão | Uso |
|---|---|---|
| `PORT` | `8000` | Porta do servidor |
| `ADMIN_PASSWORD` | gerada | Senha inicial do admin |
| `SECRET_KEY` | gerada em `.secret_key` | Assinatura de sessão/CSRF |
| `DATA_DIR` | pasta do projeto | Onde ficam banco e uploads |

## O que já funciona

- Home com recentes, populares, categorias, podcasts, autores e
  estatísticas calculadas do banco (nada fictício)
- Livros: grade/lista, filtros (gênero, autor, idioma, ano, formato),
  página própria com download sem login e obras relacionadas
- Autores unificados: mesmo nome = mesmo registro, página com todas as obras
- Upload comunitário sem conta (PDF/EPUB/TXT/MOBI até 50 MB), com
  declaração de autorização, validação de extensão + conteúdo (magic
  bytes), hash SHA-256 e capa gerada automaticamente se não enviar
- Podcasts: publicação sem conta, episódios agrupados por programa,
  player com play/pause, progresso, volume, velocidade e ±15s
- Busca global com sugestões instantâneas, tolerância a erro de
  digitação e ordenação por relevância/data/popularidade
- Denúncia sem conta, rate limiting, proteção XSS/SQLi, sessão admin
  assinada + CSRF, URLs amigáveis, sitemap.xml, robots.txt, Open Graph
- Tema escuro (padrão, paleta do projeto) e claro, responsivo

## Estrutura

```
app.py            aplicação inteira (servidor + rotas + interface)
seed_data/        textos de domínio público semeados na 1ª execução
partedemin.db     banco SQLite (criado na 1ª execução)
uploads/          capas/ livros/ audios/ autores/ (criado na 1ª execução)
```

Tabelas: `books`, `authors`, `categories`, `book_categories`,
`book_files`, `podcasts`, `podcast_episodes`, `files`, `downloads`,
`reports`, `administrators`.

## Publicar na internet (próximo passo)

Esta versão roda em qualquer servidor com Python (VPS, Render, Railway,
Fly.io). Para escalar como no plano original (Next.js + PostgreSQL +
S3 + Vercel), a migração natural é: trocar SQLite por PostgreSQL,
mover `uploads/` para um bucket S3 e colocar um proxy HTTPS na frente.
Isso exige contas nesses serviços — o código atual já separa banco,
arquivos e segredos (variáveis de ambiente) para facilitar essa troca.
