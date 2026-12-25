// Engineering worker-only host primitives. Never assign the GUI process to this lifetime.
using System;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace BraNative {
    public static class FileIO {
        [ThreadStatic] static byte[] buffer;

        public static string CopyHash(Stream input, Stream output, Action check) {
            if (buffer == null) buffer = new byte[1024 * 1024];
            using (var digest = System.Security.Cryptography.SHA256.Create()) {
                var watch = Stopwatch.StartNew();
                if (check != null) check();
                int count;
                while ((count = input.Read(buffer, 0, buffer.Length)) != 0) {
                    if (output != null) output.Write(buffer, 0, count);
                    digest.TransformBlock(buffer, 0, count, buffer, 0);
                    if (check != null && watch.ElapsedMilliseconds >= 100) {
                        check();
                        watch.Restart();
                    }
                }
                digest.TransformFinalBlock(new byte[0], 0, 0);
                if (check != null) check();
                return BitConverter.ToString(digest.Hash).Replace("-", "").ToLowerInvariant();
            }
        }

        public static void AssertNoReparsePath(string path) {
            if (path.StartsWith(@"\\?\") || path.StartsWith(@"\\.\"))
                throw new ArgumentException("Use ordinary absolute paths, not device paths");
            string current = Path.GetFullPath(path);
            while (!String.IsNullOrEmpty(current)) {
                string io = current.StartsWith(@"\\") ?
                    @"\\?\UNC\" + current.Substring(2) : @"\\?\" + current;
                FileAttributes attributes = 0;
                try { attributes = File.GetAttributes(io); }
                catch (FileNotFoundException) { }
                catch (DirectoryNotFoundException) { }
                if ((attributes & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("No linked managed paths");
                current = Path.GetDirectoryName(current);
            }
        }

        public static void CopyStreams(Stream[] inputs, Stream[] outputs, string[] hashes, Action check) {
            if (inputs.Length == 0 || inputs.Length > 4 || inputs.Length != outputs.Length || inputs.Length != hashes.Length)
                throw new ArgumentException("Invalid extraction batch");
            if (check != null) check();
            using (var cancel = new CancellationTokenSource()) {
                var options = new ParallelOptions { MaxDegreeOfParallelism = Math.Min(4, Environment.ProcessorCount), CancellationToken = cancel.Token };
                var work = Task.Run(() => Parallel.For(0, inputs.Length, options, i => {
                    string digest = CopyHash(inputs[i], outputs[i], () => cancel.Token.ThrowIfCancellationRequested());
                    if (!String.Equals(digest, hashes[i], StringComparison.Ordinal)) throw new IOException("Extracted result digest mismatch; staging retained");
                }));
                try {
                    while (!work.Wait(100)) { if (check != null) check(); }
                    if (check != null) check();
                } catch {
                    cancel.Cancel();
                    try { work.Wait(); } catch { }
                    throw;
                }
            }
        }

        // One bounded set of archive readers avoids a PowerShell/task round trip
        // for every four files. Each worker owns its reader and streams.
        public static void ExtractVerifiedResults(string archivePath, string root,
                string[] names, long[] sizes, string[] hashes, Action check) {
            if (names == null || names.Length == 0 || names.Length > 100000 ||
                sizes == null || hashes == null || names.Length != sizes.Length || names.Length != hashes.Length)
                throw new ArgumentException("Invalid result inventory");
            string prefix = Path.GetFullPath(root).TrimEnd('\\') + "\\";
            int workers = Math.Min(4, Math.Min(Environment.ProcessorCount, names.Length));
            // Prefer large members and share a bounded queue. Fixed strides can
            // leave most BAM bytes in only one or two lanes beside tiny BAIs.
            int[] order = new int[names.Length];
            for (int i = 0; i < order.Length; i++) order[i] = i;
            Array.Sort(order, (a, b) => {
                int bySize = sizes[b].CompareTo(sizes[a]);
                return bySize != 0 ? bySize : a.CompareTo(b);
            });
            int next = -1;
            if (check != null) check();
            using (var cancel = new CancellationTokenSource()) {
                var options = new ParallelOptions { MaxDegreeOfParallelism = workers, CancellationToken = cancel.Token };
                var work = Task.Run(() => Parallel.For(0, workers, options, lane => {
                    using (var archive = System.IO.Compression.ZipFile.OpenRead(archivePath)) {
                        if (archive.Entries.Count != names.Length) throw new IOException("Result inventory changed");
                        int slot;
                        while ((slot = Interlocked.Increment(ref next)) < order.Length) {
                            int i = order[slot];
                            cancel.Token.ThrowIfCancellationRequested();
                            var entry = archive.Entries[i];
                            if (!String.Equals(entry.FullName, names[i], StringComparison.Ordinal) || entry.Length != sizes[i])
                                throw new IOException("Result archive changed");
                            string target = Path.GetFullPath(Path.Combine(prefix, names[i].Replace('/', '\\')));
                            if (!target.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) throw new IOException("Unsafe result path");
                            AssertNoReparsePath(target);
                            string io = target.StartsWith(@"\\") ? @"\\?\UNC\" + target.Substring(2) : @"\\?\" + target;
                            Directory.CreateDirectory(Path.GetDirectoryName(io));
                            using (var incoming = entry.Open())
                            using (var outgoing = File.Open(io, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                                string digest = CopyHash(incoming, outgoing, () => cancel.Token.ThrowIfCancellationRequested());
                                if (outgoing.Length != sizes[i] || !String.Equals(digest, hashes[i], StringComparison.Ordinal))
                                    throw new IOException("Extracted result digest mismatch; staging retained");
                            }
                        }
                    }
                }));
                try {
                    while (!work.Wait(100)) { if (check != null) check(); }
                    if (check != null) check();
                } catch {
                    cancel.Cancel();
                    try { work.Wait(); } catch { }
                    throw;
                }
            }
        }

        public static void VerifyFiles(string root, string[] paths, long[] sizes, string[] hashes, Action check, int workers) {
            if (paths == null || sizes == null || hashes == null || paths.Length == 0 ||
                paths.Length != sizes.Length || paths.Length != hashes.Length)
                throw new ArgumentException("Invalid verification inventory");
            string prefix = Path.GetFullPath(root).TrimEnd('\\') + "\\";
            if (check != null) check();
            using (var cancel = new CancellationTokenSource()) {
                var options = new ParallelOptions {
                    MaxDegreeOfParallelism = Math.Max(1, Math.Min(4, Math.Min(workers, Environment.ProcessorCount))),
                    CancellationToken = cancel.Token
                };
                var work = Task.Run(() => {
                    Parallel.For(0, paths.Length, options, i => {
                        cancel.Token.ThrowIfCancellationRequested();
                        string file = Path.GetFullPath(Path.Combine(prefix, paths[i]));
                        if (!file.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                            throw new IOException("Unsafe publication path");
                        AssertNoReparsePath(file);
                        string io = file.StartsWith(@"\\") ? @"\\?\UNC\" + file.Substring(2) : @"\\?\" + file;
                        if (new FileInfo(io).Length != sizes[i])
                            throw new IOException("Verified result changed; source retained");
                        // Retain the hash helper's second reparse check before opening.
                        AssertNoReparsePath(file);
                        using (var input = File.OpenRead(io)) {
                            string digest = CopyHash(input, null, () => cancel.Token.ThrowIfCancellationRequested());
                            if (!String.Equals(digest, hashes[i], StringComparison.Ordinal))
                                throw new IOException("Verified result changed; source retained");
                        }
                    });
                });
                try {
                    while (!work.Wait(100)) { if (check != null) check(); }
                    if (check != null) check();
                } catch {
                    cancel.Cancel();
                    try { work.Wait(); } catch { }
                    throw;
                }
            }
        }
    }
    public static class Host {
        [DllImport("WinHvPlatform.dll", ExactSpelling=true)]
        static extern int WHvGetCapability(int code, IntPtr buffer, uint size, out uint written);
        [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr security, string name);
        [DllImport("kernel32.dll", SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll", SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job, int code, ref Limits info, uint size);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
        [StructLayout(LayoutKind.Sequential)] struct Basic {
            public long ProcessTime, JobTime; public uint Flags; public UIntPtr MinWorking, MaxWorking;
            public uint ActiveProcesses; public UIntPtr Affinity; public uint Priority, Scheduling;
        }
        [StructLayout(LayoutKind.Sequential)] struct Counters { public ulong ReadCount, WriteCount, OtherCount, ReadBytes, WriteBytes, OtherBytes; }
        [StructLayout(LayoutKind.Sequential)] struct Limits {
            public Basic Basic; public Counters Io; public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
        }
        static IntPtr lifetime;
        public static void SaveIsoStream(object source, string destination) {
            System.Runtime.InteropServices.ComTypes.IStream image=(System.Runtime.InteropServices.ComTypes.IStream)source;
            System.Runtime.InteropServices.ComTypes.STATSTG stat;image.Stat(out stat,1);
            if(stat.cbSize<32768 || stat.cbSize>32*1024*1024)throw new ArgumentException("Invalid enrollment ISO size");
            IntPtr count=Marshal.AllocHGlobal(4);
            try {
                using(FileStream output=new FileStream(destination,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
                    byte[] chunk=new byte[65536];long copied=0;
                    while(copied<stat.cbSize) {
                        int wanted=(int)Math.Min(chunk.Length,stat.cbSize-copied);
                        image.Read(chunk,wanted,count);int read=Marshal.ReadInt32(count);
                        if(read<=0 || read>wanted)throw new IOException("Incomplete enrollment ISO stream");
                        output.Write(chunk,0,read);copied+=read;
                    }
                    output.Flush(true);
                }
            } finally { Marshal.FreeHGlobal(count); }
        }
        public static bool WhpxAvailable() {
            if (!Environment.Is64BitProcess) return false;
            IntPtr buffer=Marshal.AllocHGlobal(8);
            try { uint written; Marshal.WriteInt64(buffer,0); return WHvGetCapability(0,buffer,8,out written)==0 && written>=4 && Marshal.ReadInt32(buffer)!=0; }
            catch (DllNotFoundException) { return false; }
            catch (EntryPointNotFoundException) { return false; }
            finally { Marshal.FreeHGlobal(buffer); }
        }
        public static void OwnWorkerLifetime() {
            if (lifetime!=IntPtr.Zero) throw new InvalidOperationException("Worker already owned");
            IntPtr handle=CreateJobObject(IntPtr.Zero,null);
            if (handle==IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
            Limits info=new Limits(); info.Basic.Flags=0x2000; // KILL_ON_JOB_CLOSE
            if (!SetInformationJobObject(handle,9,ref info,(uint)Marshal.SizeOf(typeof(Limits))) ||
                !AssignProcessToJobObject(handle,Process.GetCurrentProcess().Handle)) {
                int error=Marshal.GetLastWin32Error(); CloseHandle(handle); throw new System.ComponentModel.Win32Exception(error);
            }
            // The sole handle closes at worker exit/crash, killing only inherited owned children.
            lifetime=handle;
        }
    }

    public sealed class Qmp : IDisposable {
        readonly Process process; readonly ConcurrentQueue<string> messages=new ConcurrentQueue<string>();
        readonly AutoResetEvent available=new AutoResetEvent(false); readonly Thread reader;
        volatile bool finished;
        public Qmp(Process ownedProcess) {
            process=ownedProcess;reader=new Thread(Read);reader.IsBackground=true;reader.Start();
        }
        void Read() {
            try {
                StringBuilder line=new StringBuilder();int next;
                while ((next=process.StandardOutput.Read())!=-1) {
                    if (next==10) { if(messages.Count>=64)break;messages.Enqueue(line.ToString());line.Length=0;available.Set(); }
                    else { if(line.Length>=65536)break;line.Append((char)next); }
                }
            } catch (IOException) { }
              catch (ObjectDisposedException) { }
            finally { finished=true;available.Set(); }
        }
        public void Send(string json) {
            if(json.Length>4096 || json.IndexOf('\n')!=-1 || json.IndexOf('\r')!=-1)throw new ArgumentException("Malformed QMP request");
            byte[] bytes=Encoding.UTF8.GetBytes(json+"\n");process.StandardInput.BaseStream.Write(bytes,0,bytes.Length);process.StandardInput.BaseStream.Flush();
        }
        public string Next(int milliseconds) {
            Stopwatch timer=Stopwatch.StartNew();string message;
            do {
                if(messages.TryDequeue(out message))return message;
                if(finished)throw new IOException("Owned QMP stream closed");
                available.WaitOne(Math.Max(1,milliseconds-(int)timer.ElapsedMilliseconds));
            } while(timer.ElapsedMilliseconds<milliseconds);
            throw new TimeoutException("Owned QMP response timed out");
        }
        public void Dispose() { if(!finished && !process.HasExited)throw new InvalidOperationException("Stop owned runtime before closing QMP");reader.Join(1000);available.Dispose(); }
    }
}
