# Publicar o Partedemin Archiver

## Opção A — Railway (1º mês grátis, recomendado p/ começar)
1. Crie conta em railway.app (trial de US$ 5 por até 30 dias, sem cartão).
2. New Project → Deploy from GitHub repo (suba esta pasta) ou `railway up`.
3. No serviço, adicione um Volume montado em `/data`
   (é onde ficam banco SQLite e uploads — sem volume, perde tudo no restart).
4. Variáveis: `DATA_DIR=/data`, `ADMIN_PASSWORD=<senha forte>`.
   A porta é injetada pela Railway na variável `PORT` automaticamente.
5. Settings → Networking → Generate Domain (link público imediato)
   ou Custom Domain para ligar seu domínio próprio.

## Opção B — Oracle Cloud Always Free (R$ 0 para sempre)
VPS ARM gratuita permanente (2 OCPU / 12 GB / 200 GB). Exige cartão só
para verificação. Nela: instalar Docker, `docker build -t partedemin .`,
rodar com volume em /data e um proxy HTTPS (Caddy) na frente.

## Opção C — Render (grátis, com ressalva)
O plano free dorme após 15 min e NÃO tem disco persistente:
uploads e banco local somem a cada restart. Só serve para vitrine,
não para a biblioteca de verdade.

## Domínio
- `.com.br` direto no registro.br: R$ 40/ano (Pix), renovação igual.
- `.nom.br` (pessoa física): R$ 40 por 3 anos — o mais barato.
- Promoções de R$ 1 no 1º ano (Hostinger/HostGator) renovam a R$ 65–71.
