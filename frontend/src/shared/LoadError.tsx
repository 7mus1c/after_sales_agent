export function LoadError({ message, reload }: { message: string; reload: () => void }) {
  return <div className="panel empty"><p role="alert">{message}</p><button onClick={reload}>重试</button></div>
}
