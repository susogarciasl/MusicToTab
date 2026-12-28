import Link from "next/link";
import { AUTH_DISABLED } from "../lib/api";

export default function HomePage() {
  return (
    <div>
      <h1>Music transcription from MP3</h1>
      <p>
        Turn recordings into editable scores and tablature for piano, guitar, bass, and drums.
      </p>
      <p>
        {AUTH_DISABLED ? (
          <Link href="/projects">Enter</Link>
        ) : (
          <>
            <Link href="/login">Sign in with Google</Link> · <Link href="/projects">View projects</Link>
          </>
        )}
      </p>
    </div>
  );
}
