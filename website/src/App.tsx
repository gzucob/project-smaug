import { useEffect, useState } from 'react';
import { detectPlatform, dockerURL, downloadURL, githubURL, installerName, launchCommand, parsePublishedRelease } from './downloads';
import type { Edition, Platform, PublishedRelease } from './downloads';

export function App() {
  const [platform, setPlatform] = useState<Platform | ''>(() => detectPlatform(navigator.userAgent));
  const [edition, setEdition] = useState<Edition>('full');
  const [release, setRelease] = useState<PublishedRelease | null>(null);
  const [loading, setLoading] = useState(true);
  const filename = release?.version ? installerName(release.version) : '';
  const checksum = downloadURL(release, filename + '.sha256');
  const download = checksum && downloadURL(release, filename);

  useEffect(() => {
    const controller = new AbortController();
    fetch(`${import.meta.env.BASE_URL}release.json`, { signal: controller.signal })
      .then((response) => { if (!response.ok) throw new Error('Release unavailable'); return response.json(); })
      .then((data: unknown) => { if (!controller.signal.aborted) setRelease(parsePublishedRelease(data)); })
      .catch(() => { /* Keep downloads disabled until the package is verified. */ })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, []);

  return (
    <div className="page-shell">
      <a className="skip-link" href="#download">Ir para o download</a>
      <header className="flex items-center justify-between gap-6 py-7">
        <a className="brand flex items-center gap-3" href={import.meta.env.BASE_URL} aria-label="Smaug, início">
          <img src={`${import.meta.env.BASE_URL}smaug.svg`} width="38" height="38" alt="" />
          <span>SMAUG</span>
        </a>
        <a className="quiet-link" href={githubURL}>GitHub <span aria-hidden="true">↗</span></a>
      </header>

      <main>
        <section className="hero grid items-center gap-12 lg:grid-cols-[1.1fr_1fr] lg:gap-16" aria-labelledby="page-title">
          <div>
            <p className="eyebrow">DADOS PÚBLICOS · CVM E B3</p>
            <h1 id="page-title">Análise de ações,<br />no seu computador.</h1>
            <p className="intro">Indicadores, demonstrações financeiras e históricos em uma aplicação local.</p>
          </div>

          <section id="download" className="download-panel" aria-labelledby="download-title">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <h2 id="download-title">Baixar o Smaug</h2>
              {release?.version && <span className="version">{release.version.split('-')[0]}</span>}
            </div>
            <p className="edition-description mt-4">Um único ZIP para Windows, macOS e Linux. Compatível com Intel, AMD e ARM64.</p>
            <div aria-live="polite">
              {download ? (
                <a className="download-button flex items-center justify-between gap-4" href={download}>
                  <span>Baixar Smaug (.zip)</span><span aria-hidden="true">↓</span>
                </a>
              ) : <button className="download-button w-full" disabled>{loading ? 'Verificando versão…' : 'Instalador indisponível'}</button>}
              <p className="download-note">{download && checksum ? <>Docker Compose · <a href={checksum}>Verificar SHA-256</a></> : !loading && 'O pacote Compose ainda não está disponível.'}</p>
            </div>
          </section>
        </section>

        <section className="getting-started" aria-labelledby="start-title">
          <h2 id="start-title">Para começar</h2>
          <div className="grid items-end gap-5 sm:grid-cols-2 mt-5">
            <label className="field-label">Sistema
              <select value={platform} onChange={(event) => setPlatform(event.target.value as Platform)}>
                <option value="" disabled>Escolha o sistema</option>
                <option value="windows">Windows</option>
                <option value="macos">macOS</option>
                <option value="linux">Linux</option>
              </select>
            </label>
            <fieldset className="edition-selector mt-5 grid grid-cols-2 gap-1">
              <legend className="sr-only">Versão do Smaug</legend>
              {(['full', 'backend'] as const).map((value) => (
                <label key={value} className="edition-option">
                  <input type="radio" name="edition" value={value} checked={edition === value} onChange={() => setEdition(value)} />
                  <span>{value === 'full' ? 'Completo' : 'Backend'}</span>
                </label>
              ))}
            </fieldset>
          </div>
          <p className="edition-description">{edition === 'full' ? 'Interface web, API e MCP.' : 'API e MCP, sem interface web.'} Os mesmos dados nas duas versões.</p>
          <ol className="mt-7 grid gap-7 md:grid-cols-3 md:gap-9">
            <li><span className="step-number" aria-hidden="true">1</span><h3>Inicie o Docker</h3><p><a href={dockerURL(platform)}>Instale o Docker Desktop <span aria-hidden="true">↗</span></a> e aguarde a inicialização.</p></li>
            <li><span className="step-number" aria-hidden="true">2</span><h3>Extraia o ZIP</h3><p>Guarde a pasta para futuras atualizações. Abra o terminal nessa pasta.</p></li>
            <li><span className="step-number" aria-hidden="true">3</span><h3>Execute o instalador</h3><p>{platform ? <code>{launchCommand(platform, edition)}</code> : 'Escolha o sistema para ver o comando.'}</p></li>
          </ol>
        </section>
      </main>

      <footer className="flex flex-wrap items-center justify-between gap-5 py-7">
        <span>Smaug</span>
        <nav aria-label="Guias" className="flex flex-wrap gap-x-6 gap-y-3">
          <a href={`${githubURL}/blob/main/docs/installation.md`}>Instalação</a>
          <a href={`${githubURL}/blob/main/docs/mcp.md`}>Configurar MCP</a>
          <a href={`${githubURL}/blob/main/docs/development.md`}>Desenvolvimento</a>
        </nav>
      </footer>
    </div>
  );
}
