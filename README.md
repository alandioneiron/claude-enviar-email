# enviar-email: uma skill para o Claude enviar e-mails por você

Com este plugin para o [Claude Code](https://claude.com/claude-code), o Claude envia e-mails com anexos pela **sua própria conta**. Exemplos de pedido:

- "manda o relatório pro meu e-mail"
- "envia esses PDFs para cliente@empresa.com.br com cópia para o financeiro"

O envio funciona com o servidor de e-mail da sua empresa (cPanel/HostGator, Locaweb e similares), Google Workspace/Gmail, Microsoft 365/Outlook, Yahoo e UOL.

- Funciona em **Windows e macOS**.
- Usa só a biblioteca padrão do Python, sem `pip install`.
- Na primeira vez, uma janela pede seus dados. Ela detecta o servidor pelo seu e-mail e testa o login antes de salvar.
- A assinatura pode ser uma **imagem** (PNG/JPG), um texto editável, ou os dois.
- Cada e-mail enviado também é salvo na sua pasta **Enviados**.
- Quando a mensagem vai para outra pessoa e o texto foi escrito pelo Claude, ele mostra uma prévia e espera a sua confirmação.

## Instalação

**1. Python 3.8 ou mais novo**

- **Windows:** baixe em <https://www.python.org/downloads/>. No instalador, marque **"Add python.exe to PATH"**.
- **macOS:** rode `xcode-select --install` ou baixe em python.org.

**2. Plugin**

```
claude plugin marketplace add alandioneiron/claude-enviar-email
claude plugin install enviar-email@claude-enviar-email
```

Também dá para fazer de dentro do Claude Code, digitando `/plugin marketplace add alandioneiron/claude-enviar-email` e depois `/plugin install enviar-email@claude-enviar-email`.

**3. Primeiro uso.** Peça ao Claude: "configura meu e-mail".

## Segurança

- **A senha fica só no seu computador.**
  - No Windows, fica cifrada pelo próprio Windows (DPAPI). Só o seu usuário consegue decifrá-la.
  - No macOS, fica no **Keychain**.
- O Claude nunca vê nem digita a sua senha: quem preenche a janela é você.
- **Gmail e Yahoo** exigem uma **senha de app**. Senha de app é diferente da senha normal da conta.
- No **Microsoft 365**, o administrador precisa liberar o SMTP AUTH para a sua conta.
- Configuração, imagem da assinatura e registro dos envios (`envios.log`) ficam em:
  - Windows: `%APPDATA%\claude-enviar-email\`
  - macOS: `~/Library/Application Support/claude-enviar-email/`

## Distribuir para a sua empresa

Dá para deixar os dados da empresa prontos para toda a equipe: nome, rodapé da assinatura e servidor. Assim, cada pessoa só preenche nome, e-mail e senha.

1. Faça um **fork** deste repositório. Ele pode ser privado.
2. Copie `plugins/enviar-email/skills/enviar-email/empresa.exemplo.json` para `empresa.json`, na mesma pasta, e preencha os dados:

   ```json
   {
     "nome": "Minha Empresa Ltda",
     "nome_curto": "Minha Empresa",
     "dominio": "minhaempresa.com.br",
     "smtp": "mail.minhaempresa.com.br",
     "porta_smtp": 587,
     "imap": "mail.minhaempresa.com.br",
     "porta_imap": 993,
     "rodape": ["(11) 0000-0000 | contato@minhaempresa.com.br", "www.minhaempresa.com.br"]
   }
   ```

   O que cada campo faz:

   | Campo | Para que serve |
   |---|---|
   | `nome` | Aparece na assinatura. |
   | `nome_curto` | Vai no remetente, no formato "Fulano - Minha Empresa". |
   | `dominio` | Já vem preenchido no campo de e-mail da janela. |
   | `smtp`, `imap` e portas | Definem o servidor e dispensam a detecção automática. |
   | `rodape` | Linhas finais da assinatura em texto. |

   Todos os campos são opcionais. Porta 587 usa STARTTLS e porta 465 usa SSL direto.

3. Mude o `name` em `.claude-plugin/marketplace.json` para o nome da sua empresa, por exemplo `minhaempresa`. Faça o commit e publique.
4. A equipe instala com:
   ```
   claude plugin marketplace add SUA-ORG/SEU-FORK
   claude plugin install enviar-email@minhaempresa
   ```
5. Atualizações chegam com `claude plugin marketplace update minhaempresa`.

O que cada pessoa salva na janela tem prioridade sobre o `empresa.json`.

## Como funciona

A skill (`SKILL.md`) ensina o Claude a usar `scripts/enviar_email.py`:

```
python enviar_email.py status
python enviar_email.py configurar
python enviar_email.py testar
python enviar_email.py enviar mensagem.json [--simular]
```

O arquivo `mensagem.json` tem `para`, `cc`, `cco`, `assunto`, `corpo`, `html`, `anexos` e `semAssinatura`. O formato completo está no `SKILL.md`. O limite de anexos é de 20 MB por e-mail.
